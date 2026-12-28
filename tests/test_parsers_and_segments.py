"""Hermetic unit tests for LLVM segment expansion, parsers, merger, paths, and formatters."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from py_llvm_cov import (
    CoverageSegment,
    discover_coverage_artifacts,
    expand_llvm_segments,
    format_llvm_cov_report,
    is_external_rust_path,
    merge_reports,
    normalize_coverage_path,
    parse_cobertura,
    parse_codecov_json,
    parse_coverage_artifact,
    parse_coveralls_json,
    parse_lcov,
    parse_llvm_cov_json,
    parse_tarpaulin_json,
    to_enaible_json,
    to_lcov,
)
from py_llvm_cov.llvm_segments import parse_raw_segment
from py_llvm_cov.paths import to_posix_path
from tests.oracle import parse_llvm_cov_total_row


def test_expand_llvm_segments_expands_multiline_covered_and_uncovered_regions() -> None:
    """Critical fix: interior lines of multi-line regions MUST be expanded, not dropped."""
    # Covered region spans lines 2..5 (count=3), then uncovered region spans lines 8..11 (count=0).
    segments = [
        [2, 1, 3, True, True, False],
        [5, 10, 0, False, False, False],
        [8, 1, 0, True, True, False],
        [11, 2, 0, False, False, False],
    ]
    expanded = expand_llvm_segments(segments)
    assert expanded.line_hits == {
        2: 3,
        3: 3,
        4: 3,
        5: 3,
        8: 0,
        9: 0,
        10: 0,
        11: 0,
    }
    assert expanded.lines.count == 8
    assert expanded.lines.covered == 4
    assert expanded.lines.notcovered == 4
    assert expanded.lines.percent == pytest.approx(50.0)
    assert expanded.regions.count == 2
    assert expanded.regions.covered == 1


def test_expand_llvm_segments_handles_gap_regions_and_multi_segment_lines() -> None:
    """Gap regions must not mark empty lines as executable; multi-segment lines take max count."""
    segments = [
        # Line 1: two segments on same line: uncovered 0 + covered 5 -> max=5
        CoverageSegment(line=1, col=1, count=0, has_count=True, is_region_entry=True),
        CoverageSegment(line=1, col=15, count=5, has_count=True, is_region_entry=True),
        # Gap region spanning lines 1..4 should NOT mark lines 2, 3 as executable!
        CoverageSegment(line=1, col=25, count=5, has_count=True, is_region_entry=False, is_gap_region=True),
        CoverageSegment(line=4, col=1, count=0, has_count=False, is_region_entry=False, is_gap_region=False),
        # Line 5: v2.0.0 5-tuple style active region ending at col 1 of line 7 (col 1 end shouldn't map line 7)
        CoverageSegment(line=5, col=1, count=2, has_count=True, is_region_entry=True),
        CoverageSegment(line=7, col=1, count=0, has_count=False, is_region_entry=False),
    ]
    expanded = expand_llvm_segments(segments)
    assert expanded.line_hits == {1: 5, 5: 2, 6: 2}
    assert expanded.lines.count == 3
    assert expanded.lines.covered == 3
    assert expanded.regions.count == 3
    assert expanded.regions.covered == 2


def test_parse_llvm_cov_json_best_covered_instantiation_group_and_branches() -> None:
    """Generic instantiations group by primary span and pick best-covered instantiation."""
    payload = {
        "type": "llvm.coverage.json.export",
        "version": "2.0.1",
        "data": [
            {
                "files": [
                    {
                        "filename": "/github/workspace/src/lib.rs",
                        "segments": [
                            [1, 1, 5, True, True, False],
                            [4, 2, 0, False, False, False],
                        ],
                        "branches": [
                            [2, 8, 2, 16, 3, 0, 0, 0, 4],
                        ],
                        "summary": {
                            "lines": {"count": 4, "covered": 4, "percent": 100.0},
                            "regions": {"count": 2, "covered": 2, "notcovered": 0, "percent": 100.0},
                            "functions": {"count": 1, "covered": 1, "percent": 100.0},
                            "instantiations": {"count": 2, "covered": 1, "percent": 50.0},
                            "branches": {"count": 2, "covered": 1, "notcovered": 1, "percent": 50.0},
                        },
                    },
                    {
                        "filename": "/root/.cargo/registry/src/index.crates.io/dep-0.1/src/lib.rs",
                        "segments": [[1, 1, 0, True, True, False]],
                    },
                ],
                "functions": [
                    {
                        "name": "generic_fn<u8>",
                        "count": 0,
                        "filenames": ["/github/workspace/src/lib.rs"],
                        "regions": [
                            [1, 1, 2, 20, 0, 0, 0, 0],
                            [3, 5, 4, 2, 0, 0, 0, 0],
                        ],
                        "branches": [[2, 8, 2, 16, 0, 0, 0, 0, 4]],
                    },
                    {
                        "name": "generic_fn<i32>",
                        "count": 5,
                        "filenames": ["/github/workspace/src/lib.rs"],
                        "regions": [
                            [1, 1, 2, 20, 5, 0, 0, 0],
                            [3, 5, 4, 2, 5, 0, 0, 0],
                        ],
                        "branches": [[2, 8, 2, 16, 3, 0, 0, 0, 4]],
                    },
                ],
            }
        ],
    }

    report = parse_llvm_cov_json(payload, repo_root=Path("/tmp/fake-repo"))
    # External cargo registry path filtered out cleanly!
    assert len(report.files) == 1
    f = report.files[0]
    assert f.filename == "src/lib.rs"
    assert f.line_hits == {1: 5, 2: 5, 3: 5, 4: 5}
    assert f.summary.lines.count == 4
    assert f.summary.lines.covered == 4
    assert f.summary.regions.count == 2
    assert f.summary.regions.covered == 2
    assert f.summary.functions.count == 1
    assert f.summary.functions.covered == 1
    assert f.summary.instantiations.count == 2
    assert f.summary.instantiations.covered == 1
    assert f.summary.branches.count == 2
    assert f.summary.branches.covered == 1

    table = format_llvm_cov_report(report)
    total_row = parse_llvm_cov_total_row(table)
    assert total_row["line_tot"] == 4
    assert total_row["line_miss"] == 0
    assert total_row["line_pct"] == "100.00%"
    assert total_row["br_tot"] == 2
    assert total_row["br_miss"] == 1
    assert total_row["br_pct"] == "50.00%"


def test_parse_llvm_cov_summary_only_json() -> None:
    payload = {
        "type": "llvm.coverage.json.export",
        "version": "2.0.1",
        "data": [
            {
                "files": [
                    {
                        "filename": "src/main.rs",
                        "summary": {
                            "lines": {"count": 10, "covered": 8, "percent": 80.0},
                            "regions": {"count": 12, "covered": 9, "notcovered": 3, "percent": 75.0},
                            "functions": {"count": 3, "covered": 2, "percent": 66.67},
                            "instantiations": {"count": 3, "covered": 2, "percent": 66.67},
                            "branches": {"count": 4, "covered": 3, "notcovered": 1, "percent": 75.0},
                        },
                    }
                ]
            }
        ],
    }
    rep = parse_llvm_cov_json(payload)
    assert rep.summary.lines.count == 10
    assert rep.summary.lines.covered == 8
    assert rep.overall_coverage_pct == pytest.approx(80.0)


def test_parse_tarpaulin_coveralls_codecov_lcov_cobertura_and_merge(tmp_path: Path) -> None:
    # 1. Tarpaulin JSON
    tarp_json = {
        "files": [
            {
                "path": ["", "github", "workspace", "src", "alpha.rs"],
                "content": "",
                "traces": [
                    {"line": 10, "address": [], "length": 1, "stats": {"Line": 2}},
                    {"line": 11, "address": [], "length": 1, "stats": {"Line": 0}},
                ],
                "covered": 1,
                "coverable": 2,
            }
        ]
    }
    r_tarp = parse_tarpaulin_json(tarp_json, repo_root=tmp_path)
    assert len(r_tarp.files) == 1
    assert r_tarp.files[0].filename == "src/alpha.rs"
    assert r_tarp.files[0].line_hits == {10: 2, 11: 0}

    # 2. Coveralls JSON (used by clap via cargo tarpaulin --out Coveralls)
    cov_alls = {
        "source_files": [
            {
                "name": "src/alpha.rs",
                "coverage": [None, None, None, None, None, None, None, None, None, 1, 3, 0],
            }
        ]
    }
    r_covalls = parse_coveralls_json(cov_alls)
    assert r_covalls.files[0].line_hits == {10: 1, 11: 3, 12: 0}

    # 3. Codecov JSON (used by datafusion via cargo-llvm-cov -> Codecov)
    codecov = {
        "coverage": {
            "src/beta.rs": {"1": 4, "2": 0, "3": "1/2", "4": None},
        }
    }
    r_codecov = parse_codecov_json(codecov)
    assert r_codecov.files[0].line_hits == {1: 4, 2: 0, 3: 1}
    assert r_codecov.files[0].summary.branches.count == 2
    assert r_codecov.files[0].summary.branches.covered == 1

    # 4. LCOV
    lcov_text = (
        "SF:/__w/myrepo/myrepo/src/gamma.rs\n"
        "FN:1,my_fn\n"
        "FNDA:4,my_fn\n"
        "FNF:1\n"
        "FNH:1\n"
        "DA:1,4\n"
        "DA:2,0\n"
        "BRDA:2,0,0,1\n"
        "BRDA:2,0,1,0\n"
        "LF:2\n"
        "LH:1\n"
        "end_of_record\n"
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "gamma.rs").write_text("fn my_fn() {}\n", encoding="utf-8")
    r_lcov = parse_lcov(lcov_text, repo_root=tmp_path)
    assert r_lcov.files[0].filename == "src/gamma.rs"
    assert r_lcov.files[0].summary.lines.covered == 1
    assert r_lcov.files[0].summary.branches.count == 2
    assert r_lcov.files[0].summary.branches.covered == 1

    # 5. Cobertura XML
    cobertura_xml = """<?xml version="1.0"?>
    <coverage line-rate="0.5" branch-rate="0.5" lines-valid="2" lines-covered="1">
      <sources><source>/github/workspace</source></sources>
      <packages>
        <package name="src">
          <classes>
            <class filename="src/delta.rs" name="delta">
              <methods>
                <method name="delta::run" line-rate="1.0">
                  <lines><line number="1" hits="2"/></lines>
                </method>
              </methods>
              <lines>
                <line number="1" hits="2" branch="true" condition-coverage="50% (1/2)"/>
                <line number="2" hits="0" branch="false"/>
              </lines>
            </class>
          </classes>
        </package>
      </packages>
    </coverage>
    """
    r_cob = parse_cobertura(cobertura_xml)
    assert r_cob.files[0].filename == "src/delta.rs"
    assert r_cob.files[0].line_hits == {1: 2, 2: 0}
    assert r_cob.files[0].summary.branches.count == 2
    assert r_cob.files[0].summary.branches.covered == 1

    # 6. Merge all 5 reports together!
    merged = merge_reports([r_tarp, r_covalls, r_codecov, r_lcov, r_cob])
    by_fn = merged.by_filename()
    assert set(by_fn.keys()) == {"src/alpha.rs", "src/beta.rs", "src/gamma.rs", "src/delta.rs"}
    # alpha.rs merged: line 10 = 2+1=3, line 11 = 0+3=3, line 12 = 0 -> 2/3 covered!
    assert by_fn["src/alpha.rs"].line_hits == {10: 3, 11: 3, 12: 0}
    assert by_fn["src/alpha.rs"].summary.lines.covered == 2
    assert by_fn["src/alpha.rs"].summary.lines.count == 3

    # Round-trip LCOV and Enaible JSON
    lcov_out = to_lcov(merged)
    assert "SF:src/alpha.rs" in lcov_out
    assert "DA:11,3" in lcov_out
    enaible = to_enaible_json(merged)
    assert enaible["tool"] == "py-llvm-cov"
    assert enaible["language"] == "rust"
    assert enaible["mode"] == "runtime"
    assert enaible["summary"]["files_measured"] == 4


def test_parse_coverage_artifact_autodetect_and_xxe_guard(tmp_path: Path) -> None:
    tarp_file = tmp_path / "tarpaulin.json"
    tarp_file.write_text(
        json.dumps({"files": [{"path": ["src", "lib.rs"], "traces": [{"line": 1, "stats": {"Line": 1}}]}]}),
        encoding="utf-8",
    )
    rep = parse_coverage_artifact(tarp_file)
    assert rep.source_format == "tarpaulin-json"
    assert rep.summary.lines.covered == 1

    # Reject <!ENTITY and all unsafe <!DOCTYPE constructs (case-insensitive)
    unsafe_payloads = [
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><coverage/>',
        '<!doctype coverage [<!entity x "boom">]><coverage/>',
        '<!ENTITY standalone "val"><coverage/>',
        '<!DOCTYPE coverage SYSTEM "http://evil.example/xxe.dtd"><coverage/>',
        '<!doctype coverage system "file:///etc/passwd"><coverage/>',
        '<!DOCTYPE coverage PUBLIC "-//EVIL//DTD//EN" "http://evil.example/x.dtd"><coverage/>',
        "<!DOCTYPE coverage []><coverage/>",
        '<!DOCTYPE foo SYSTEM "https://cobertura.sourceforge.net/xml/coverage-04.dtd"><coverage/>',
        '<!DOCTYPE coverage SYSTEM "https://cobertura.sourceforge.net/xml/coverage-04.dtd" []><coverage/>',
        (
            '<!DOCTYPE coverage SYSTEM "https://cobertura.sourceforge.net/xml/coverage-04.dtd">\n'
            '<!DOCTYPE coverage SYSTEM "https://cobertura.sourceforge.net/xml/coverage-04.dtd">\n'
            "<coverage/>"
        ),
        '<!DOCTYPE coverage SYSTEM "https://cobertura.sourceforge.net/xml/coverage-04.dtd\'><coverage/>',
        "<!DOCTYPE coverage [ <coverage/>",
    ]
    for idx, xml_body in enumerate(unsafe_payloads):
        bad_file = tmp_path / f"bad_{idx}.xml"
        bad_file.write_text(xml_body, encoding="utf-8")
        with pytest.raises(ValueError, match=r"(?i)(ENTITY|DOCTYPE|DTD)"):
            parse_cobertura(bad_file)

    # Canonical benign Cobertura DTD emitted by `cargo llvm-cov report --cobertura` is stripped safely
    benign_xml = (
        '<?xml version="1.0" ?>\n'
        '<!DOCTYPE coverage SYSTEM "https://cobertura.sourceforge.net/xml/coverage-04.dtd">\n'
        '<coverage><packages><package name="src"><classes>'
        '<class filename="src/lib.rs"><lines><line number="1" hits="2"/></lines></class>'
        "</classes></package></packages></coverage>\n"
    )
    ok_rep = parse_cobertura(benign_xml)
    assert ok_rep.summary.lines.covered == 1

    # Single-quoted / http / multiline canonical Cobertura DTD also works when allow_cobertura_dtd=True
    benign_single = benign_xml.replace(
        '"https://cobertura.sourceforge.net/xml/coverage-04.dtd"',
        "\n  'http://cobertura.sourceforge.net/xml/coverage-04.dtd'",
    )
    assert parse_cobertura(benign_single).summary.lines.covered == 1

    # Strict allow_cobertura_dtd=False rejects even the canonical Cobertura DTD
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_cobertura(benign_xml, allow_cobertura_dtd=False)


def test_path_normalization_and_external_filtering(tmp_path: Path) -> None:
    (tmp_path / "crates" / "core" / "src").mkdir(parents=True)
    (tmp_path / "crates" / "core" / "src" / "lib.rs").write_text("", encoding="utf-8")

    assert is_external_rust_path("/Users/dev/.cargo/registry/src/index.crates.io/serde/src/lib.rs")
    assert is_external_rust_path("/rustc/abcdef123/library/core/src/option.rs")
    assert not is_external_rust_path("/github/workspace/crates/core/src/lib.rs")

    assert (
        normalize_coverage_path("/github/workspace/crates/core/src/lib.rs", repo_root=tmp_path)
        == "crates/core/src/lib.rs"
    )
    assert (
        normalize_coverage_path("/__w/org/repo/crates/core/src/lib.rs", repo_root=tmp_path)
        == "crates/core/src/lib.rs"
    )
    assert (
        normalize_coverage_path("/arbitrary/ci/build/crates/core/src/lib.rs", repo_root=tmp_path)
        == "crates/core/src/lib.rs"
    )


def test_v012_segment_and_region_oom_span_bounds() -> None:
    """Audit #1: crafted huge line numbers or spans must raise ValueError instead of OOM."""
    with pytest.raises(ValueError, match="exceeds maximum"):
        expand_llvm_segments(
            [
                [1, 1, 1, True, True, False],
                [1_000_000_000, 1, 0, False, False, False],
            ]
        )

    # Even within MAX_LINE_NUMBER, an absurd single interior span > MAX_SPAN_LINES raises ValueError.
    with pytest.raises(ValueError, match="exceeds maximum allowed span"):
        expand_llvm_segments(
            [
                [1, 1, 1, True, True, False],
                [700_000, 1, 0, False, False, False],
            ]
        )

    # Crafted function region `[1, 1, 1_000_000_000, 1, 1, 0, 0, 0]` must raise ValueError.
    crafted_region_payload = {
        "type": "llvm.coverage.json.export",
        "version": "2.0.1",
        "data": [
            {
                "files": [
                    {
                        "filename": "src/lib.rs",
                        "segments": [[1, 1, 1, True, True, False]],
                    }
                ],
                "functions": [
                    {
                        "name": "dos_fn",
                        "count": 1,
                        "filenames": ["src/lib.rs"],
                        "regions": [[1, 1, 1_000_000_000, 1, 1, 0, 0, 0]],
                    }
                ],
            }
        ],
    }
    with pytest.raises(ValueError, match="exceeds maximum"):
        parse_llvm_cov_json(crafted_region_payload)

    crafted_wide_region = {
        "type": "llvm.coverage.json.export",
        "version": "2.0.1",
        "data": [
            {
                "files": [
                    {
                        "filename": "src/lib.rs",
                        "segments": [[1, 1, 1, True, True, False]],
                    }
                ],
                "functions": [
                    {
                        "name": "wide_fn",
                        "count": 1,
                        "filenames": ["src/lib.rs"],
                        "regions": [[1, 1, 700_000, 1, 1, 0, 0, 0]],
                    }
                ],
            }
        ],
    }
    with pytest.raises(ValueError, match="exceeds maximum allowed span"):
        parse_llvm_cov_json(crafted_wide_region)


def test_v012_normalize_path_preserves_dotfiles_and_traversal(tmp_path: Path) -> None:
    """Audit #2: never use str.lstrip('./') which strips '../' traversal and leading dots."""
    assert normalize_coverage_path("../../outside.rs", repo_root=tmp_path) == "../../outside.rs"
    assert normalize_coverage_path(".hidden/lib.rs", repo_root=tmp_path) == ".hidden/lib.rs"
    assert normalize_coverage_path("./.hidden/lib.rs", repo_root=tmp_path) == ".hidden/lib.rs"
    assert normalize_coverage_path("././src/lib.rs", repo_root=tmp_path) == "src/lib.rs"
    assert normalize_coverage_path("../../outside.rs", repo_root=None) == "../../outside.rs"
    assert normalize_coverage_path(".hidden/lib.rs", repo_root=None) == ".hidden/lib.rs"


def test_v012_non_dict_functions_and_infinity_guards() -> None:
    """Audit #3: non-dict function entries must not raise AttributeError; Infinity raises ValueError."""
    # Non-dict item in data[].functions must be skipped cleanly (no AttributeError).
    rep = parse_llvm_cov_json({"data": [{"functions": [123, None, "bad"], "files": []}]})
    assert rep.files == ()

    # JSON Infinity literal rejected via parse_constant (no OverflowError).
    with pytest.raises(ValueError, match="numeric constant"):
        parse_llvm_cov_json(
            '{"data": [{"files": [{"filename": "src/lib.rs", "segments": [[1, 1, Infinity, true, true, false]]}]}]}'
        )
    # In-memory float("inf") rejected via strict int check (no OverflowError).
    with pytest.raises(ValueError, match="Expected integer"):
        parse_llvm_cov_json(
            {
                "data": [
                    {
                        "files": [
                            {
                                "filename": "src/lib.rs",
                                "segments": [[1, 1, float("inf"), True, True, False]],
                            }
                        ]
                    }
                ]
            }
        )
    with pytest.raises(ValueError, match="Expected integer"):
        parse_tarpaulin_json(
            {
                "files": [
                    {
                        "path": ["src", "lib.rs"],
                        "traces": [{"line": 1, "stats": {"Line": float("inf")}}],
                    }
                ]
            }
        )
    with pytest.raises(ValueError, match="Expected integer"):
        parse_coveralls_json(
            {"source_files": [{"name": "src/lib.rs", "coverage": [float("inf")]}]}
        )


def test_v012_rejects_bool_coercion_negative_null_filename_and_str_segments() -> None:
    """Audit #4: strict int (no bool), line>0, count>=0, no str/bytes segments, skip null filenames."""
    # Reject str/bytes passed as segment sequence
    with pytest.raises(ValueError, match="expected list/tuple"):
        parse_raw_segment("123456")
    with pytest.raises(ValueError, match="expected list/tuple"):
        parse_raw_segment(b"123456")

    # Reject bools, line <= 0, and negative counts in LLVM segments
    for bad_seg in (
        [True, 1, 1, True, True, False],
        [1, False, 1, True, True, False],
        [1, 1, True, True, True, False],
        [0, 1, 1, True, True, False],
        [-5, 1, 1, True, True, False],
        [1, 1, -1, True, True, False],
    ):
        with pytest.raises(ValueError):
            parse_raw_segment(bad_seg)

    # Skip null / non-string filenames instead of turning None into "None"
    rep_llvm = parse_llvm_cov_json(
        {
            "data": [
                {
                    "files": [
                        {"filename": None, "segments": [[1, 1, 1, True, True, False]]},
                        {"filename": 42, "segments": [[1, 1, 1, True, True, False]]},
                    ]
                }
            ]
        }
    )
    assert rep_llvm.files == ()

    rep_covalls = parse_coveralls_json(
        {"source_files": [{"name": None, "coverage": [1]}, {"name": 123, "coverage": [1]}]}
    )
    assert rep_covalls.files == ()

    # Reject bool / negative / line<=0 in Tarpaulin & Coveralls
    for bad_trace in (
        {"line": True, "stats": {"Line": 1}},
        {"line": 0, "stats": {"Line": 1}},
        {"line": 1, "stats": {"Line": True}},
        {"line": 1, "stats": {"Line": -2}},
        {"line": 1, "stats": True},
    ):
        with pytest.raises(ValueError):
            parse_tarpaulin_json({"files": [{"path": ["src", "lib.rs"], "traces": [bad_trace]}]})

    for bad_cov in ([True], [False], [-1]):
        with pytest.raises(ValueError):
            parse_coveralls_json({"source_files": [{"name": "src/lib.rs", "coverage": bad_cov}]})


def test_v012_windows_tarpaulin_path_list_and_symlink_discovery(tmp_path: Path) -> None:
    """Audit #5: Windows tarpaulin path component lists normalize cleanly; symlinks skipped."""
    assert to_posix_path("C:\\\\Users\\\\repo\\\\src\\\\lib.rs") == "C:/Users/repo/src/lib.rs"
    tarp = {
        "files": [
            {
                "path": ["C:\\", "Users", "repo", "src", "lib.rs"],
                "traces": [{"line": 1, "stats": {"Line": 3}}],
            }
        ]
    }
    rep = parse_tarpaulin_json(tarp)
    assert rep.files[0].filename == "C:/Users/repo/src/lib.rs"

    # Symlinked artifact and symlinked coverage/ dir must be skipped by discover_coverage_artifacts.
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "lcov.info"
    secret.write_text("SF:src/lib.rs\nDA:1,1\nend_of_record\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "lcov.info").symlink_to(secret)
    (repo / "coverage").symlink_to(outside)
    real_cov = repo / "cobertura.xml"
    real_cov.write_text("<coverage/>", encoding="utf-8")

    discovered = discover_coverage_artifacts(repo)
    assert [p.name for p in discovered] == ["cobertura.xml"]
