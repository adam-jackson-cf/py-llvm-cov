"""Opt-in runtime coverage collection runner (``cargo llvm-cov`` / ``cargo tarpaulin``).

Never runs automatically: callers must opt in explicitly via ``collect_coverage(...)`` or
``analyze_repository(..., run_tests=True)``. All build and report outputs are isolated in
a temporary directory (``CARGO_TARGET_DIR`` + temp output path) so the target repository
stays clean, bounded by ``timeout_seconds``, and fails closed with structured warnings
(never fabricating static coverage percentages).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from py_llvm_cov.models import CoverageReport
from py_llvm_cov.parsers import (
    parse_coverage_artifact,
    parse_llvm_cov_json,
    parse_tarpaulin_json,
)

RunnerToolChoice = Literal["auto", "llvm-cov", "tarpaulin"]
RunnerToolUsed = Literal["cargo-llvm-cov", "cargo-tarpaulin", "existing_artifact", "none"]


@dataclass(frozen=True)
class CoverageCollectionResult:
    """Structured outcome of an opt-in ``collect_coverage`` execution."""

    report: CoverageReport | None
    tool_used: RunnerToolUsed
    artifact_path: str | None = None
    succeeded: bool = False
    exit_code: int | None = None
    timed_out: bool = False
    warnings: tuple[str, ...] = ()


def _locate_cargo_bin() -> tuple[str, dict[str, str]] | None:
    """Locate ``cargo`` executable and PATH environment (supporting rustup toolchains)."""
    cargo = shutil.which("cargo")
    env = dict(os.environ)
    if cargo:
        return cargo, env

    rustup = shutil.which("rustup")
    if rustup:
        try:
            proc = subprocess.run(
                [rustup, "which", "cargo"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                cand = Path(proc.stdout.strip())
                if cand.is_file():
                    env["PATH"] = f"{cand.parent}:{env.get('PATH', '')}"
                    return str(cand), env
        except (OSError, subprocess.SubprocessError):
            pass

    fallback = Path.home() / ".cargo" / "bin" / "cargo"
    if fallback.is_file():
        env["PATH"] = f"{fallback.parent}:{env.get('PATH', '')}"
        return str(fallback), env

    return None


def _probe_cargo_subcommand(
    cargo_path: str,
    subcommand: str,
    env: dict[str, str],
) -> bool:
    """Return True if ``cargo <subcommand> --version`` succeeds."""
    try:
        proc = subprocess.run(
            [cargo_path, subcommand, "--version"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _detect_coverage_tool(
    prefer_tool: RunnerToolChoice,
) -> tuple[str, Literal["cargo-llvm-cov", "cargo-tarpaulin"], dict[str, str]] | None:
    """Detect an installed Cargo coverage subcommand respecting *prefer_tool*."""
    located = _locate_cargo_bin()
    if located is None:
        return None
    cargo_path, env = located

    order: tuple[tuple[str, Literal["cargo-llvm-cov", "cargo-tarpaulin"]], ...]
    if prefer_tool == "llvm-cov":
        order = (("llvm-cov", "cargo-llvm-cov"),)
    elif prefer_tool == "tarpaulin":
        order = (("tarpaulin", "cargo-tarpaulin"),)
    else:
        order = (("llvm-cov", "cargo-llvm-cov"), ("tarpaulin", "cargo-tarpaulin"))

    for subcmd, label in order:
        if _probe_cargo_subcommand(cargo_path, subcmd, env):
            return cargo_path, label, env
    return None


def _summarize_failure_output(stdout: str, stderr: str) -> str:
    lines = [ln.strip() for ln in (stderr or stdout).splitlines() if ln.strip()]
    return " | ".join(lines[-3:]) if lines else "no diagnostic output"


def collect_coverage(
    repo_root: Path | str,
    *,
    timeout_seconds: float = 300.0,
    prefer_tool: RunnerToolChoice = "auto",
    extra_args: Sequence[str] = (),
    reuse_existing: bool = False,
    known_repo_files: set[str] | None = None,
) -> CoverageCollectionResult:
    """Opt-in runtime Rust coverage collector using ``cargo llvm-cov`` or ``cargo tarpaulin``.

    Writes all build artifacts and coverage JSON outputs into an isolated temporary
    directory so *repo_root* remains unmodified. Fails closed with structured warnings
    if the toolchain is absent, times out, exits non-zero, or emits unreadable output
    (never fabricating coverage percentages).

    Args:
        repo_root: Root directory of the target Rust repository (must contain ``Cargo.toml``).
        timeout_seconds: Hard wall-clock timeout in seconds for the coverage command.
        prefer_tool: ``"auto"`` (prefer ``cargo-llvm-cov``, fallback to ``cargo-tarpaulin``),
            ``"llvm-cov"``, or ``"tarpaulin"``.
        extra_args: Additional CLI flags forwarded to the Cargo coverage subcommand.
        reuse_existing: If True and a valid ``llvm-cov`` or ``tarpaulin`` JSON artifact
            already exists in standard repo paths, parse and return it without running Cargo.
        known_repo_files: Optional set of repo-relative paths for path normalization.
    """
    if timeout_seconds <= 0:
        raise ValueError(f"timeout_seconds must be positive, got {timeout_seconds}")

    root = Path(repo_root).resolve()
    if not root.is_dir():
        return CoverageCollectionResult(
            report=None,
            tool_used="none",
            succeeded=False,
            warnings=(f"Coverage collection skipped: directory not found ({root})",),
        )

    if reuse_existing:
        from py_llvm_cov.analyzer import discover_coverage_artifacts

        for cand in discover_coverage_artifacts(root):
            if cand.suffix.lower() != ".json":
                continue
            try:
                parsed = parse_coverage_artifact(
                    cand,
                    repo_root=root,
                    known_repo_files=known_repo_files,
                )
            except (OSError, ValueError):
                continue
            if parsed.source_format in ("llvm-cov-json", "tarpaulin-json"):
                return CoverageCollectionResult(
                    report=parsed,
                    tool_used="existing_artifact",
                    artifact_path=str(cand),
                    succeeded=True,
                )

    if not (root / "Cargo.toml").is_file():
        return CoverageCollectionResult(
            report=None,
            tool_used="none",
            succeeded=False,
            warnings=(f"Coverage collection skipped: Cargo.toml not found in {root}",),
        )

    detected = _detect_coverage_tool(prefer_tool)
    if detected is None:
        return CoverageCollectionResult(
            report=None,
            tool_used="none",
            succeeded=False,
            warnings=(
                "Coverage collection failed closed: neither cargo-llvm-cov nor "
                f"cargo-tarpaulin is available (prefer_tool={prefer_tool!r})",
            ),
        )

    cargo_path, tool_label, base_env = detected
    lockfile_path = root / "Cargo.lock"
    had_lockfile = lockfile_path.exists()

    try:
        with tempfile.TemporaryDirectory(prefix="py-llvm-cov-") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            target_dir = tmp_dir / "target"
            env = dict(base_env)
            env["CARGO_TARGET_DIR"] = str(target_dir)

            if tool_label == "cargo-llvm-cov":
                out_json = tmp_dir / "llvm-cov.json"
                cmd = [
                    cargo_path,
                    "llvm-cov",
                    "--json",
                    "--output-path",
                    str(out_json),
                    *extra_args,
                ]
            else:
                out_dir = tmp_dir / "tarpaulin-out"
                out_dir.mkdir(parents=True, exist_ok=True)
                out_json = out_dir / "tarpaulin-report.json"
                cmd = [
                    cargo_path,
                    "tarpaulin",
                    "--out",
                    "Json",
                    "--output-dir",
                    str(out_dir),
                    "--target-dir",
                    str(target_dir),
                    *extra_args,
                ]

            try:
                proc = subprocess.run(
                    cmd,
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return CoverageCollectionResult(
                    report=None,
                    tool_used=tool_label,
                    succeeded=False,
                    timed_out=True,
                    warnings=(
                        f"{tool_label} timed out after {timeout_seconds:g}s; "
                        "failing closed without coverage percentages",
                    ),
                )
            except OSError as exc:
                return CoverageCollectionResult(
                    report=None,
                    tool_used=tool_label,
                    succeeded=False,
                    warnings=(f"Failed to launch {tool_label}: {exc}",),
                )

            if proc.returncode != 0:
                detail = _summarize_failure_output(proc.stdout, proc.stderr)
                return CoverageCollectionResult(
                    report=None,
                    tool_used=tool_label,
                    succeeded=False,
                    exit_code=proc.returncode,
                    warnings=(
                        f"{tool_label} exited with status {proc.returncode}: {detail}",
                    ),
                )

            if not out_json.is_file() or out_json.stat().st_size == 0:
                return CoverageCollectionResult(
                    report=None,
                    tool_used=tool_label,
                    succeeded=False,
                    exit_code=proc.returncode,
                    warnings=(
                        f"{tool_label} completed with exit code 0 but did not produce {out_json.name}",
                    ),
                )

            try:
                if tool_label == "cargo-llvm-cov":
                    report = parse_llvm_cov_json(
                        out_json,
                        repo_root=root,
                        known_repo_files=known_repo_files,
                    )
                else:
                    report = parse_tarpaulin_json(
                        out_json,
                        repo_root=root,
                        known_repo_files=known_repo_files,
                    )
            except (OSError, ValueError) as exc:
                return CoverageCollectionResult(
                    report=None,
                    tool_used=tool_label,
                    succeeded=False,
                    exit_code=proc.returncode,
                    warnings=(f"Failed to parse {tool_label} output JSON: {exc}",),
                )

            return CoverageCollectionResult(
                report=report,
                tool_used=tool_label,
                succeeded=True,
                exit_code=proc.returncode,
                warnings=report.warnings,
            )
    finally:
        # Clean up Cargo.lock if Cargo generated one in a lockless library crate.
        if not had_lockfile and lockfile_path.is_file() and not lockfile_path.is_symlink():
            with contextlib.suppress(OSError):
                lockfile_path.unlink()
