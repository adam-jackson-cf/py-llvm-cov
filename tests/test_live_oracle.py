"""Live differential parity tests against the real ``cargo-llvm-cov`` toolchain."""

from __future__ import annotations

from pathlib import Path

import pytest

from py_llvm_cov import (
    format_llvm_cov_report,
    parse_cobertura,
    parse_lcov,
    parse_llvm_cov_json,
)
from tests.oracle import (
    find_cargo_llvm_cov,
    parse_llvm_cov_total_row,
    run_live_cargo_llvm_cov,
)

ANYHOW_REPO = Path(
    "/Users/adamjackson/Projects/work/enaible-analyzers/.repo-test-suite/public-corpus/rust/anyhow"
)
SERDE_JSON_REPO = Path(
    "/Users/adamjackson/Projects/work/enaible-analyzers/.repo-test-suite/public-corpus/rust/json"
)


def _assert_zero_pp_parity(json_payload: dict[str, object], lcov_text: str = "") -> None:
    """Assert 0.00 pp parity across every file and every LLVM metric against live oracle."""
    rep = parse_llvm_cov_json(json_payload, exclude_external=False)
    data_list = json_payload["data"]
    assert isinstance(data_list, list) and data_list
    entry = data_list[0]
    assert isinstance(entry, dict)

    for raw_file in entry["files"]:
        fn = raw_file["filename"]
        exp_sum = raw_file["summary"]
        got = rep.by_filename()[fn]
        for metric in ("lines", "regions", "functions", "instantiations", "branches"):
            exp_m = exp_sum[metric]
            got_m = getattr(got.summary, metric)
            assert (got_m.count, got_m.covered) == (exp_m["count"], exp_m["covered"]), (
                f"Parity mismatch for {fn} [{metric}]: "
                f"expected {exp_m['covered']}/{exp_m['count']}, "
                f"got {got_m.covered}/{got_m.count}"
            )

    exp_totals = entry["totals"]
    got_totals = rep.summary.to_llvm_dict()
    for metric in ("lines", "regions", "functions", "instantiations", "branches"):
        e = exp_totals[metric]
        g = got_totals[metric]
        assert (g["count"], g["covered"]) == (e["count"], e["covered"]), (
            f"Total parity mismatch [{metric}]: expected {e}, got {g}"
        )
        assert abs(float(g["percent"]) - float(e["percent"])) < 1e-9

    if lcov_text:
        lcov_rep = parse_lcov(lcov_text, exclude_external=False)
        for fname, lf in lcov_rep.by_filename().items():
            if fname in rep.by_filename():
                assert rep.by_filename()[fname].line_hits == lf.line_hits


@pytest.mark.live_oracle
def test_live_oracle_synthetic_multifile_crate(tmp_path: Path) -> None:
    """Run live ``cargo llvm-cov`` on a synthetic crate covering closures, generics, macros, and multiline regions."""
    if find_cargo_llvm_cov() is None:
        pytest.skip("cargo-llvm-cov not installed")

    crate_dir = tmp_path / "synth_crate"
    (crate_dir / "src").mkdir(parents=True)
    (crate_dir / "Cargo.toml").write_text(
        '[package]\nname = "synth_parity"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (crate_dir / "src" / "lib.rs").write_text(
        """pub mod helpers;

pub fn multiline(a: i32, b: i32) -> i32 {
    let val = a
        + b
        + if a > 0 {
            a * 3
        } else {
            -1
        };
    val
}

pub fn pick_generic<T: PartialOrd + Copy>(x: T, y: T) -> T {
    if x > y {
        x
    } else {
        y
    }
}

pub fn closure_same_line(xs: &[i32]) -> i32 {
    xs.iter().map(|&n| if n % 2 == 0 { n / 2 } else { n * 3 + 1 }).sum()
}

pub fn dead_multiline(x: i32) -> i32 {
    let y = x
        + 10
        + 20;
    if y > 0 {
        y
    } else {
        0
    }
}

macro_rules! clamp_pos {
    ($v:expr) => {
        if $v > 0 { $v } else { 0 }
    };
}

pub fn with_macro(x: i32) -> i32 {
    clamp_pos!(x)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn run_all() {
        assert_eq!(multiline(2, 3), 11);
        assert_eq!(pick_generic(5, 2), 5);
        assert_eq!(pick_generic(1.0_f64, 4.0_f64), 4.0);
        assert_eq!(closure_same_line(&[2, 4]), 3);
        assert_eq!(with_macro(7), 7);
        assert_eq!(helpers::square(4), 16);
    }
}
""",
        encoding="utf-8",
    )
    (crate_dir / "src" / "helpers.rs").write_text(
        """pub fn square(x: i32) -> i32 {
    x * x
}

pub fn unexecuted(x: i32) -> i32 {
    let z = x
        + 1;
    z * 2
}
""",
        encoding="utf-8",
    )

    live = run_live_cargo_llvm_cov(
        crate_dir,
        work_dir=tmp_path / "work",
        include_lcov=True,
        include_cobertura=True,
        include_summary=True,
    )
    _assert_zero_pp_parity(live.json_payload, lcov_text=live.lcov_text)

    # Verify `format_llvm_cov_report` TOTAL row matches live `cargo llvm-cov report` verbatim!
    rep = parse_llvm_cov_json(live.json_payload, repo_root=crate_dir)
    rendered = format_llvm_cov_report(rep)
    assert parse_llvm_cov_total_row(rendered) == parse_llvm_cov_total_row(live.summary_table)

    # Verify Cobertura parser handles real `cargo llvm-cov report --cobertura` XML cleanly.
    cob_rep = parse_cobertura(live.cobertura_xml, repo_root=crate_dir)
    assert len(cob_rep.files) == 2
    assert cob_rep.summary.lines.covered > 0


@pytest.mark.live_oracle
def test_live_oracle_real_anyhow_corpus_repo(tmp_path: Path) -> None:
    """Live differential parity against real `cargo llvm-cov` on corpus repo `anyhow`."""
    if find_cargo_llvm_cov() is None:
        pytest.skip("cargo-llvm-cov not installed")
    if not ANYHOW_REPO.is_dir():
        pytest.skip(f"Corpus repo not present: {ANYHOW_REPO}")

    live = run_live_cargo_llvm_cov(
        ANYHOW_REPO,
        work_dir=tmp_path / "anyhow_work",
        extra_args=("--lib",),
        include_lcov=True,
        include_summary=True,
    )
    _assert_zero_pp_parity(live.json_payload, lcov_text=live.lcov_text)

    rep = parse_llvm_cov_json(live.json_payload, repo_root=ANYHOW_REPO)
    assert parse_llvm_cov_total_row(format_llvm_cov_report(rep)) == parse_llvm_cov_total_row(
        live.summary_table
    )


@pytest.mark.live_oracle
def test_live_oracle_real_serde_json_corpus_repo(tmp_path: Path) -> None:
    """Live differential parity against real `cargo llvm-cov` on corpus repo `serde_json`."""
    if find_cargo_llvm_cov() is None:
        pytest.skip("cargo-llvm-cov not installed")
    if not SERDE_JSON_REPO.is_dir():
        pytest.skip(f"Corpus repo not present: {SERDE_JSON_REPO}")

    live = run_live_cargo_llvm_cov(
        SERDE_JSON_REPO,
        work_dir=tmp_path / "serde_work",
        extra_args=("--test", "test"),
        include_lcov=True,
        include_summary=True,
    )
    _assert_zero_pp_parity(live.json_payload, lcov_text=live.lcov_text)

    rep = parse_llvm_cov_json(live.json_payload, repo_root=SERDE_JSON_REPO)
    assert parse_llvm_cov_total_row(format_llvm_cov_report(rep)) == parse_llvm_cov_total_row(
        live.summary_table
    )
