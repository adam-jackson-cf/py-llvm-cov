"""Conceptual and live tests for opt-in ``collect_coverage`` and ``analyze_repository(run_tests=True)``."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import py_llvm_cov.analyzer as analyzer_mod
import py_llvm_cov.runner as runner_mod
from py_llvm_cov import analyze_repository, collect_coverage, to_enaible_json
from py_llvm_cov.cli import main
from tests.oracle import find_cargo_llvm_cov


def _make_mini_crate(tmp_path: Path) -> Path:
    crate = tmp_path / "mini_crate"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text(
        '[package]\nname = "mini_crate"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (crate / "src" / "lib.rs").write_text(
        """pub fn add(a: i32, b: i32) -> i32 {
    a + b
}

pub fn unused(x: i32) -> i32 {
    x * 2
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_add() {
        assert_eq!(add(2, 3), 5);
    }
}
""",
        encoding="utf-8",
    )
    return crate


def test_default_run_tests_is_false_and_never_runs_cargo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default ``analyze_repository`` MUST NOT invoke cargo or collect_coverage."""
    crate = _make_mini_crate(tmp_path)

    def _forbid_collect(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("collect_coverage must not be called when run_tests=False")

    monkeypatch.setattr(analyzer_mod, "collect_coverage", _forbid_collect)
    rep = analyze_repository(crate)
    assert rep.mode == "static_reachability"
    assert rep.overall_coverage_pct is None


def test_run_tests_reuses_existing_fresh_json_without_invoking_cargo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a valid llvm-cov/tarpaulin JSON already exists, run_tests=True reuses it."""
    crate = _make_mini_crate(tmp_path)
    (crate / "llvm-cov.json").write_text(
        json.dumps(
            {
                "type": "llvm.coverage.json.export",
                "version": "2.0.1",
                "data": [
                    {
                        "files": [
                            {
                                "filename": str(crate / "src" / "lib.rs"),
                                "segments": [
                                    [1, 1, 1, True, True, False],
                                    [3, 2, 0, False, False, False],
                                ],
                            }
                        ]
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    def _forbid_collect(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("collect_coverage must not run when fresh llvm-cov.json exists")

    monkeypatch.setattr(analyzer_mod, "collect_coverage", _forbid_collect)
    rep = analyze_repository(crate, run_tests=True)
    assert rep.mode == "runtime"
    assert rep.overall_coverage_pct == 100.0

    # Also verify collect_coverage(..., reuse_existing=True) directly
    monkeypatch.setattr(
        runner_mod,
        "_detect_coverage_tool",
        lambda _p: (_ for _ in ()).throw(AssertionError("should not detect tool")),
    )
    res = collect_coverage(crate, reuse_existing=True)
    assert res.succeeded
    assert res.tool_used == "existing_artifact"
    assert res.report is not None
    assert res.report.overall_coverage_pct == 100.0


def test_fail_closed_when_toolchain_absent_never_fabricates_percentages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Absent cargo/llvm-cov/tarpaulin fails closed with warnings and coverage_pct=None."""
    crate = _make_mini_crate(tmp_path)
    monkeypatch.setattr(runner_mod, "_detect_coverage_tool", lambda _pref: None)

    res = collect_coverage(crate)
    assert not res.succeeded
    assert res.report is None
    assert res.tool_used == "none"
    assert res.warnings and "neither cargo-llvm-cov nor cargo-tarpaulin" in res.warnings[0]

    rep = analyze_repository(crate, run_tests=True)
    assert rep.mode == "static_reachability"
    assert rep.overall_coverage_pct is None
    assert rep.warnings
    assert all(f.coverage_pct is None for f in rep.files)
    payload = to_enaible_json(rep)
    assert payload["summary"]["overall_coverage_pct"] is None
    assert payload["warnings"]


def test_fail_closed_on_timeout_and_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Timeouts and non-zero exits fail closed with structured warnings and clean repo."""
    crate = _make_mini_crate(tmp_path)
    before_entries = sorted(p.relative_to(crate).as_posix() for p in crate.rglob("*"))

    monkeypatch.setattr(
        runner_mod,
        "_detect_coverage_tool",
        lambda _pref: ("/usr/bin/cargo", "cargo-llvm-cov", {}),
    )

    # 1. Timeout
    def _raise_timeout(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=["cargo", "llvm-cov"], timeout=2.5)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    res_to = collect_coverage(crate, timeout_seconds=2.5)
    assert not res_to.succeeded
    assert res_to.timed_out
    assert res_to.report is None
    assert any("timed out after 2.5s" in w for w in res_to.warnings)

    # 2. Non-zero exit
    def _fail_exit(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["cargo", "llvm-cov"],
            returncode=101,
            stdout="",
            stderr="error: test failed\n",
        )

    monkeypatch.setattr(subprocess, "run", _fail_exit)
    rep = analyze_repository(crate, run_tests=True, timeout_seconds=10.0)
    assert rep.mode == "static_reachability"
    assert rep.overall_coverage_pct is None
    assert any("exited with status 101" in w for w in rep.warnings)
    assert sorted(p.relative_to(crate).as_posix() for p in crate.rglob("*")) == before_entries


def test_tarpaulin_fallback_isolates_temp_dir_and_parses_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fallback to cargo-tarpaulin writes into temp dir, keeps repo clean, and parses JSON."""
    crate = _make_mini_crate(tmp_path)
    before_entries = sorted(p.relative_to(crate).as_posix() for p in crate.rglob("*"))

    monkeypatch.setattr(
        runner_mod,
        "_detect_coverage_tool",
        lambda _pref: ("/usr/bin/cargo", "cargo-tarpaulin", {}),
    )

    seen_cmd: list[str] = []
    seen_env: dict[str, str] = {}

    def _fake_tarpaulin(
        cmd: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        seen_cmd.extend(cmd)
        seen_env.update(env)
        assert cwd == crate.resolve()
        out_dir = Path(cmd[cmd.index("--output-dir") + 1])
        report_file = out_dir / "tarpaulin-report.json"
        report_file.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "path": ["src", "lib.rs"],
                            "traces": [
                                {"line": 2, "stats": {"Line": 1}},
                                {"line": 6, "stats": {"Line": 0}},
                            ],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_tarpaulin)

    rep = analyze_repository(crate, run_tests=True, prefer_tool="tarpaulin", timeout_seconds=30.0)
    assert rep.mode == "runtime"
    assert rep.overall_coverage_pct == pytest.approx(50.0)
    assert "--out" in seen_cmd and "Json" in seen_cmd
    assert not seen_env["CARGO_TARGET_DIR"].startswith(str(crate.resolve()))
    assert sorted(p.relative_to(crate).as_posix() for p in crate.rglob("*")) == before_entries


def test_collect_coverage_validation_and_cli_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="timeout_seconds must be positive"):
        collect_coverage(tmp_path, timeout_seconds=0)

    # Non-Rust directory (no Cargo.toml) fails closed cleanly
    res = collect_coverage(tmp_path)
    assert not res.succeeded
    assert res.report is None
    assert any("Cargo.toml not found" in w for w in res.warnings)

    # CLI `--run-tests --timeout-seconds` fails closed cleanly when toolchain unavailable
    crate = _make_mini_crate(tmp_path)
    monkeypatch.setattr(runner_mod, "_detect_coverage_tool", lambda _pref: None)
    out = io.StringIO()
    err = io.StringIO()
    rc = main(
        ["analyze", str(crate), "--run-tests", "--timeout-seconds", "5", "--json"],
        stdout=out,
        stderr=err,
    )
    assert rc == 0, err.getvalue()
    payload = json.loads(out.getvalue())
    assert payload["mode"] == "static_reachability"
    assert payload["summary"]["overall_coverage_pct"] is None
    assert payload["warnings"]


@pytest.mark.live_oracle
def test_live_opt_in_collect_coverage_keeps_repo_clean(tmp_path: Path) -> None:
    """Live test: opt-in ``analyze_repository(..., run_tests=True)`` measures real coverage with zero repo dirt."""
    if find_cargo_llvm_cov() is None:
        pytest.skip("cargo-llvm-cov not installed")

    crate = _make_mini_crate(tmp_path)
    before_entries = sorted(p.relative_to(crate).as_posix() for p in crate.rglob("*"))

    rep = analyze_repository(
        crate,
        run_tests=True,
        timeout_seconds=120.0,
        runner_args=("--no-cfg-coverage",),
    )
    assert rep.mode == "runtime"
    assert rep.overall_coverage_pct is not None
    assert 0.0 < rep.overall_coverage_pct < 100.0
    assert "src/lib.rs" in rep.by_filename()
    assert rep.by_filename()["src/lib.rs"].status == "measured"

    # Target crate directory MUST remain 100% clean (no target/ or coverage files written inside it!)
    after_entries = sorted(p.relative_to(crate).as_posix() for p in crate.rglob("*"))
    assert after_entries == before_entries
