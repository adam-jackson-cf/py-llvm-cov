"""Live differential parity oracle wrapper around real ``cargo-llvm-cov`` and ``cargo``."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class LiveLlvmCovResult:
    """Outputs captured from running real ``cargo llvm-cov`` on a Rust crate."""

    json_payload: dict[str, Any]
    lcov_text: str
    cobertura_xml: str
    summary_table: str


def find_cargo_bin_dir() -> str | None:
    """Locate directory containing ``cargo`` and ``rustc`` (supporting rustup toolchains)."""
    cargo = shutil.which("cargo")
    if cargo:
        return str(Path(cargo).parent)
    rustup = shutil.which("rustup")
    if rustup:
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
                return str(cand.parent)
    default_bin = Path.home() / ".cargo" / "bin"
    if (default_bin / "cargo").is_file():
        return str(default_bin)
    return None


def find_cargo_llvm_cov() -> tuple[str, dict[str, str]] | None:
    """Return ``(cargo_path, env)`` if ``cargo llvm-cov`` is available locally, else None."""
    cargo_dir = find_cargo_bin_dir()
    if cargo_dir is None:
        return None
    env = dict(os.environ)
    env["PATH"] = f"{cargo_dir}:{env.get('PATH', '')}"
    cargo_path = str(Path(cargo_dir) / "cargo")
    proc = subprocess.run(
        [cargo_path, "llvm-cov", "--version"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return cargo_path, env


def run_live_cargo_llvm_cov(
    crate_dir: Path,
    *,
    work_dir: Path,
    extra_args: tuple[str, ...] = (),
    include_lcov: bool = True,
    include_cobertura: bool = False,
    include_summary: bool = True,
) -> LiveLlvmCovResult:
    """Run real ``cargo llvm-cov`` using an isolated ``CARGO_TARGET_DIR`` inside *work_dir*."""
    found = find_cargo_llvm_cov()
    if found is None:
        raise RuntimeError("cargo-llvm-cov is not installed on this machine")
    cargo_path, base_env = found
    env = dict(base_env)
    env["CARGO_TARGET_DIR"] = str(work_dir / "target")

    json_out = work_dir / "llvm-cov.json"
    cmd_json = [
        cargo_path,
        "llvm-cov",
        "--json",
        "--no-cfg-coverage",
        "--output-path",
        str(json_out),
        *extra_args,
    ]
    proc = subprocess.run(
        cmd_json,
        cwd=crate_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if proc.returncode != 0 or not json_out.is_file():
        raise RuntimeError(
            f"cargo llvm-cov --json failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    json_payload: dict[str, Any] = json.loads(json_out.read_text(encoding="utf-8"))

    lcov_text = ""
    if include_lcov:
        lcov_out = work_dir / "lcov.info"
        proc_lcov = subprocess.run(
            [
                cargo_path,
                "llvm-cov",
                "report",
                "--lcov",
                "--output-path",
                str(lcov_out),
            ],
            cwd=crate_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc_lcov.returncode == 0 and lcov_out.is_file():
            lcov_text = lcov_out.read_text(encoding="utf-8")

    cobertura_xml = ""
    if include_cobertura:
        cob_out = work_dir / "cobertura.xml"
        proc_cob = subprocess.run(
            [
                cargo_path,
                "llvm-cov",
                "report",
                "--cobertura",
                "--output-path",
                str(cob_out),
            ],
            cwd=crate_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc_cob.returncode == 0 and cob_out.is_file():
            cobertura_xml = cob_out.read_text(encoding="utf-8")

    summary_table = ""
    if include_summary:
        proc_sum = subprocess.run(
            [cargo_path, "llvm-cov", "report"],
            cwd=crate_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc_sum.returncode == 0:
            summary_table = proc_sum.stdout

    return LiveLlvmCovResult(
        json_payload=json_payload,
        lcov_text=lcov_text,
        cobertura_xml=cobertura_xml,
        summary_table=summary_table,
    )


_TOTAL_ROW_RE = re.compile(
    r"^TOTAL\s+"
    r"(?P<reg_tot>\d+)\s+(?P<reg_miss>\d+)\s+(?P<reg_pct>[0-9.]+%|-)\s+"
    r"(?P<fn_tot>\d+)\s+(?P<fn_miss>\d+)\s+(?P<fn_pct>[0-9.]+%|-)\s+"
    r"(?P<line_tot>\d+)\s+(?P<line_miss>\d+)\s+(?P<line_pct>[0-9.]+%|-)\s+"
    r"(?P<br_tot>\d+)\s+(?P<br_miss>\d+)\s+(?P<br_pct>[0-9.]+%|-)\s*$"
)


def parse_llvm_cov_total_row(table_text: str) -> dict[str, int | str]:
    """Extract the ``TOTAL`` row metrics from ``llvm-cov report`` / ``format_llvm_cov_report``."""
    for line in table_text.splitlines():
        m = _TOTAL_ROW_RE.match(line.strip())
        if m is not None:
            return {
                "reg_tot": int(m.group("reg_tot")),
                "reg_miss": int(m.group("reg_miss")),
                "reg_pct": m.group("reg_pct"),
                "fn_tot": int(m.group("fn_tot")),
                "fn_miss": int(m.group("fn_miss")),
                "fn_pct": m.group("fn_pct"),
                "line_tot": int(m.group("line_tot")),
                "line_miss": int(m.group("line_miss")),
                "line_pct": m.group("line_pct"),
                "br_tot": int(m.group("br_tot")),
                "br_miss": int(m.group("br_miss")),
                "br_pct": m.group("br_pct"),
            }
    raise ValueError(f"Could not find TOTAL row in llvm-cov report:\n{table_text}")
