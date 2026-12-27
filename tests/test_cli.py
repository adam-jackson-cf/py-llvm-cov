"""CLI and golden-fixture hermetic parity tests for ``py-llvm-cov``."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

from py_llvm_cov import (
    format_llvm_cov_report,
    parse_cobertura,
    parse_lcov,
    parse_llvm_cov_json,
    parse_tarpaulin_json,
)
from py_llvm_cov.cli import main
from tests.oracle import parse_llvm_cov_total_row

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def test_golden_llvm_cov_fixture_exact_zero_pp_parity() -> None:
    """Hermetic golden parity test: 0.00 pp match against authentic cargo-llvm-cov output."""
    golden_json = FIXTURES_DIR / "golden_llvm_cov.json"
    golden_lcov = FIXTURES_DIR / "golden_lcov.info"
    golden_cob = FIXTURES_DIR / "golden_cobertura.xml"
    golden_table = (FIXTURES_DIR / "golden_llvm_cov_report.txt").read_text(encoding="utf-8")

    rep = parse_llvm_cov_json(golden_json, repo_root=Path("/workspace/golden_crate"))
    rendered = format_llvm_cov_report(rep)

    exp_total = parse_llvm_cov_total_row(golden_table)
    got_total = parse_llvm_cov_total_row(rendered)
    assert got_total == exp_total

    # Cross-check expanded line hits against authentic LCOV from the same run!
    lcov_rep = parse_lcov(golden_lcov, repo_root=Path("/workspace/golden_crate"))
    for fname, fcov in rep.by_filename().items():
        lcov_f = lcov_rep.by_filename()[fname]
        assert fcov.line_hits == lcov_f.line_hits

    # Also verify Cobertura fixture parses cleanly
    cob_rep = parse_cobertura(golden_cob, repo_root=Path("/workspace/golden_crate"))
    assert len(cob_rep.files) == 2
    assert cob_rep.summary.lines.covered > 0


def test_golden_tarpaulin_fixture() -> None:
    rep = parse_tarpaulin_json(
        FIXTURES_DIR / "golden_tarpaulin.json",
        repo_root=Path("/tmp/fake"),
    )
    assert len(rep.files) == 2
    assert rep.summary.lines.count == 9
    assert rep.summary.lines.covered == 6


def test_cli_report_merge_and_analyze(tmp_path: Path) -> None:
    # 1. `report` table + `--json` + `--lcov` + `-o`
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    rc = main(
        ["report", str(FIXTURES_DIR / "golden_llvm_cov.json"), "--summary-only"],
        stdout=out_buf,
        stderr=err_buf,
    )
    assert rc == 0, err_buf.getvalue()
    assert "TOTAL" in out_buf.getvalue()
    assert "68.18%" in out_buf.getvalue()

    json_out_path = tmp_path / "out.json"
    rc = main(
        [
            "report",
            str(FIXTURES_DIR / "golden_llvm_cov.json"),
            "--json",
            "-o",
            str(json_out_path),
        ],
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )
    assert rc == 0
    payload = json.loads(json_out_path.read_text(encoding="utf-8"))
    assert payload["tool"] == "py-llvm-cov"
    assert payload["mode"] == "runtime"
    assert payload["summary"]["lines"]["count"] == 44
    assert payload["summary"]["lines"]["covered"] == 30

    # 2. `merge` LLVM JSON + Tarpaulin JSON -> LCOV
    merge_out = io.StringIO()
    rc = main(
        [
            "merge",
            str(FIXTURES_DIR / "golden_llvm_cov.json"),
            str(FIXTURES_DIR / "golden_tarpaulin.json"),
            "--repo-root",
            "/workspace/golden_crate",
            "--format",
            "lcov",
        ],
        stdout=merge_out,
        stderr=io.StringIO(),
    )
    assert rc == 0
    assert "SF:src/lib.rs" in merge_out.getvalue()
    assert "end_of_record" in merge_out.getvalue()

    # 3. `analyze` on a synthetic Rust repo
    repo = tmp_path / "mini_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "Cargo.toml").write_text(
        '[package]\nname = "mini"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (repo / "src" / "lib.rs").write_text(
        "pub fn ok() -> bool { true }\n#[cfg(test)]\nmod tests { #[test] fn t() { assert!(super::ok()); } }\n",
        encoding="utf-8",
    )
    an_out = io.StringIO()
    rc = main(["analyze", str(repo), "--json"], stdout=an_out, stderr=io.StringIO())
    assert rc == 0
    an_payload = json.loads(an_out.getvalue())
    assert an_payload["mode"] == "static_reachability"
    assert an_payload["summary"]["overall_coverage_pct"] is None
    assert an_payload["paradigms"]["inline_cfg_test_files"] == 1

    # 4. Missing file returns exit code 2
    err_buf2 = io.StringIO()
    rc = main(["report", str(tmp_path / "missing.json")], stdout=io.StringIO(), stderr=err_buf2)
    assert rc == 2
    assert "not found" in err_buf2.getvalue()

    # 5. `python -m py_llvm_cov --version`
    proc = subprocess.run(
        [sys.executable, "-m", "py_llvm_cov", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "py-llvm-cov" in proc.stdout
