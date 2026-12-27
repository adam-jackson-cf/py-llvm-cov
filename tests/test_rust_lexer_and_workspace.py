"""Hermetic tests for the streaming Rust lexer, Cargo workspace graph, and epistemic separation."""

from __future__ import annotations

import json
from pathlib import Path

from py_llvm_cov import (
    analyze_repository,
    analyze_rust_source,
    load_cargo_workspace,
    to_enaible_json,
    tokenize_rust,
)


def test_rust_lexer_quote_parity_traps_and_nested_comments() -> None:
    """Lexer must never lose quote parity on `'"'`, `'a`, `r#"..."#`, `br##"..."##`, `/* /* */ */`."""
    src = r'''
/* outer comment /* nested comment with "unmatched quote and #[cfg(test)] */ still comment */
pub fn tricky<'a, 'b: 'a>(input: &'a str) -> char {
    let quote_char = '"';
    let byte_quote = b'"';
    let escaped_quote = '\'';
    let raw_one = r#"contains "quotes" and /* not a comment */ and #[cfg(test)]"#;
    let raw_bytes = br##"nested "# still inside raw byte string"##;
    let c_str = cr#"c raw string with "quotes""#;
    let r#type = "normal \"escaped\" string";
    let _ = (input, byte_quote, escaped_quote, raw_one, raw_bytes, c_str, r#type);
    quote_char
}

#[cfg(not(test))]
pub fn prod_only() -> i32 {
    42
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn works() {
        assert_eq!(tricky("hi"), '"');
    }
}
'''
    tokens = tokenize_rust(src)
    assert any(t.kind == "lifetime" and t.value == "'a" for t in tokens)
    assert any(t.kind == "char" and t.value == "'\"'" for t in tokens)
    assert any(t.kind == "ident" and t.value == "type" for t in tokens)

    analysis = analyze_rust_source(src, path="src/tricky.rs")
    assert analysis.has_inline_tests
    cfg_blocks = [b for b in analysis.inline_test_blocks if b.kind != "test_attr"]
    assert len(cfg_blocks) == 1
    assert cfg_blocks[0].kind == "cfg_test"
    assert cfg_blocks[0].module_name == "tests"
    assert analysis.test_attr_count == 1
    assert analysis.production_code_lines > 0
    assert analysis.inline_test_lines > 0


def test_rust_lexer_compound_cfg_and_external_test_submodules() -> None:
    src = """
pub fn core_op(x: i32) -> i32 { x + 1 }

#[cfg(all(test, feature = "extra"))]
mod extra_tests {
    #[tokio::test]
    async fn async_case() {}
}

#[cfg(any(test, feature = "test-utils"))]
pub fn test_helper() -> i32 { 0 }

#[cfg(test)]
mod external_tests;

#[cfg(test)]
#[path = "custom_tests.rs"]
mod custom;
"""
    analysis = analyze_rust_source(src, path="src/core.rs")
    kinds = [b.kind for b in analysis.inline_test_blocks]
    assert "cfg_compound_test" in kinds
    assert "external_mod_test" in kinds
    assert [m.name for m in analysis.external_test_mods] == ["external_tests", "custom"]
    assert analysis.external_test_mods[1].explicit_path == "custom_tests.rs"
    assert analysis.test_attr_count == 1


def test_rust_lexer_no_256kb_truncation_dead_zone() -> None:
    """Files >300 KB with `#[cfg(test)]` at the tail must still be detected cleanly."""
    padding = "\n".join(f"pub fn pad_{i}() -> i32 {{ {i} }}" for i in range(9500))
    assert len(padding.encode("utf-8")) > 270_000
    src = (
        padding
        + "\n\n#[cfg(test)]\nmod tail_tests {\n    #[test]\n    fn tail_ok() { assert_eq!(super::pad_0(), 0); }\n}\n"
    )
    analysis = analyze_rust_source(src, path="src/huge.rs")
    assert analysis.has_inline_tests
    assert analysis.test_attr_count == 1
    assert any(b.module_name == "tail_tests" for b in analysis.inline_test_blocks)


def test_rust_lexer_doctests_and_grouped_use_trees() -> None:
    src = '''
//! Crate docs
//!
//! ```
//! let x = 1 + 1;
//! assert_eq!(x, 2);
//! ```
//!
//! ```json
//! {"not": "rust"}
//! ```

use serde_json::{self, Value as JsonVal, from_str, de::{Deserializer, MapAccess}};
pub use crate::inner::{Alpha, Beta as BetaAlias};
pub use crate::glob_mod::*;

/// Runnable doc test:
/// ```rust,edition2021
/// assert_eq!(2 * 2, 4);
/// ```
///
/// Ignored doc test:
/// ```ignore
/// panic!("skipped");
/// ```
///
/// Compile-fail doc test:
/// ```compile_fail
/// let x: i32 = "bad";
/// ```
///
/// No-run doc test:
/// ```no_run
/// loop {}
/// ```
pub fn demo() {}
'''
    analysis = analyze_rust_source(src, path="src/lib.rs")
    assert len(analysis.doc_tests) == 5
    assert analysis.runnable_doctest_count == 2
    reasons = [d.reason for d in analysis.doc_tests]
    assert reasons == ["runnable", "runnable", "ignore", "compile_fail", "no_run"]

    use_paths = {u.path for u in analysis.uses}
    assert "serde_json" in use_paths
    assert "serde_json::Value" in use_paths
    assert "serde_json::from_str" in use_paths
    assert "serde_json::de::Deserializer" in use_paths
    assert "serde_json::de::MapAccess" in use_paths
    assert "crate::inner::Alpha" in use_paths
    assert "crate::inner::Beta" in use_paths
    assert "crate::glob_mod::*" in use_paths

    alias_map = {u.path: u.alias for u in analysis.uses if u.alias}
    assert alias_map["serde_json::Value"] == "JsonVal"
    assert alias_map["crate::inner::Beta"] == "BetaAlias"


def test_workspace_reachability_denominator_hygiene_and_epistemic_separation(
    tmp_path: Path,
) -> None:
    """Verify Cargo workspace parsing, facade imports, paradigm separation, and zero fake %."""
    # Root Cargo workspace with 2 crates
    (tmp_path / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/ignored"]\n',
        encoding="utf-8",
    )
    # Crate A: library with pub use facade + inline test + external test mod + doctest + trybuild + bench + fixture
    ca = tmp_path / "crates" / "alpha"
    (ca / "src").mkdir(parents=True)
    (ca / "tests" / "ui").mkdir(parents=True)
    (ca / "benches").mkdir(parents=True)
    (ca / "resources" / "corpus").mkdir(parents=True)
    (ca / "Cargo.toml").write_text(
        '[package]\nname = "alpha-core"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (ca / "src" / "lib.rs").write_text(
        "pub mod engine;\npub mod parser;\npub use crate::parser::parse_item;\n",
        encoding="utf-8",
    )
    (ca / "src" / "engine.rs").write_text(
        "/// ```\n/// assert!(true);\n/// ```\npub fn run() {}\n#[cfg(test)]\nmod engine_tests;\n",
        encoding="utf-8",
    )
    (ca / "src" / "engine_tests.rs").write_text(
        "#[test]\nfn engine_ok() {}\n",
        encoding="utf-8",
    )
    (ca / "src" / "parser.rs").write_text(
        "pub fn parse_item() -> i32 { 1 }\n",
        encoding="utf-8",
    )
    (ca / "tests" / "integration.rs").write_text(
        "use alpha_core::{parse_item, engine::run};\n#[test]\nfn it_works() { let _ = (parse_item(), run()); }\n",
        encoding="utf-8",
    )
    (ca / "tests" / "ui" / "fail_case.rs").write_text("fn main() {}\n", encoding="utf-8")
    (ca / "tests" / "ui" / "fail_case.stderr").write_text("error[E0308]\n", encoding="utf-8")
    (ca / "benches" / "perf.rs").write_text(
        "criterion_group!(benches, bench_fn);\ncriterion_main!(benches);\n",
        encoding="utf-8",
    )
    (ca / "resources" / "corpus" / "sample.rs").write_text("fn fixture() {}\n", encoding="utf-8")
    (ca / "tests" / "query.slt").write_text("query I\nSELECT 1;\n----\n1\n", encoding="utf-8")

    ws = load_cargo_workspace(tmp_path)
    assert ws.is_workspace
    assert len(ws.crates) == 1
    assert ws.crates[0].lib_name == "alpha_core"

    # 1. Static mode (no runtime artifacts): MUST report mode="static_reachability" and coverage_pct=None!
    rep = analyze_repository(tmp_path, auto_discover=False)
    assert rep.mode == "static_reachability"
    assert rep.overall_coverage_pct is None
    by_fn = rep.by_filename()

    assert by_fn["crates/alpha/src/lib.rs"].role == "production"
    assert by_fn["crates/alpha/src/engine.rs"].role == "production"
    assert by_fn["crates/alpha/src/parser.rs"].role == "production"
    assert by_fn["crates/alpha/src/engine_tests.rs"].role == "test"
    assert by_fn["crates/alpha/tests/integration.rs"].role == "test"
    assert by_fn["crates/alpha/tests/ui/fail_case.rs"].role == "trybuild_ui"
    assert by_fn["crates/alpha/benches/perf.rs"].role == "benchmark"
    assert by_fn["crates/alpha/resources/corpus/sample.rs"].role == "fixture_or_corpus"
    assert by_fn["crates/alpha/tests/query.slt"].role == "slt_harness"

    # Grouped `use alpha_core::{parse_item, engine::run}` must resolve BOTH parser.rs and engine.rs!
    parser_reach = by_fn["crates/alpha/src/parser.rs"].reachability
    assert parser_reach is not None
    assert "direct_import" in parser_reach.signals
    assert "crates/alpha/tests/integration.rs" in parser_reach.linked_tests

    engine_reach = by_fn["crates/alpha/src/engine.rs"].reachability
    assert engine_reach is not None
    assert engine_reach.primary == "inline_cfg_test"
    assert "doctest" in engine_reach.signals
    assert "direct_import" in engine_reach.signals

    # Strict epistemic check: NO fabricated percentages!
    enaible = to_enaible_json(rep)
    assert enaible["summary"]["overall_coverage_pct"] is None
    for fobj in enaible["files"]:
        assert fobj["coverage_pct"] is None
        assert fobj["status"] in ("unmeasured", "non_executable")

    # 2. Hybrid mode: attach partial runtime coverage covering ONLY parser.rs -> engine.rs stays unmeasured!
    partial_cov = tmp_path / "partial.json"
    partial_cov.write_text(
        json.dumps(
            {
                "type": "llvm.coverage.json.export",
                "version": "2.0.1",
                "data": [
                    {
                        "files": [
                            {
                                "filename": "/github/workspace/crates/alpha/src/parser.rs",
                                "segments": [
                                    [1, 1, 3, True, True, False],
                                    [1, 32, 0, False, False, False],
                                ],
                            }
                        ]
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    hybrid = analyze_repository(tmp_path, artifacts=[partial_cov], auto_discover=False)
    assert hybrid.mode == "hybrid"
    h_by_fn = hybrid.by_filename()
    assert h_by_fn["crates/alpha/src/parser.rs"].status == "measured"
    assert h_by_fn["crates/alpha/src/parser.rs"].coverage_pct == 100.0
    # Unmeasured file MUST remain unmeasured (NOT fabricated 0.0%!)
    assert h_by_fn["crates/alpha/src/engine.rs"].status == "unmeasured"
    assert h_by_fn["crates/alpha/src/engine.rs"].coverage_pct is None
