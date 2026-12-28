"""Unit, edge-case, and property tests for ``compute_rust_reachability``."""

from __future__ import annotations

import random

from py_llvm_cov import (
    RustTestLink,
    analyze_rust_source,
    compute_rust_reachability,
    parse_cargo_crates_from_manifests,
    strip_rust_comments_and_strings,
)


def test_crate_boundary_isolation_prevents_cross_crate_leaks() -> None:
    """`crate::auth` in `crates/sub/src/foo_test.rs` must NEVER link to root or sibling `src/auth.rs`."""
    manifests = {
        "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n[package]\nname = "root-app"\n',
        "crates/sub/Cargo.toml": '[package]\nname = "sub-crate"\n',
        "crates/other/Cargo.toml": '[package]\nname = "other-crate"\n',
    }
    prod_files = [
        "src/lib.rs",
        "src/auth.rs",
        "crates/sub/src/lib.rs",
        "crates/sub/src/auth.rs",
        "crates/other/src/lib.rs",
        "crates/other/src/auth.rs",
    ]
    test_files = {
        "crates/sub/src/foo_test.rs": "use crate::auth::check;\n#[test]\nfn t() { check(); }\n",
        "crates/other/src/missing_test.rs": "use crate::nonexistent::x;\n#[test]\nfn t2() {}\n",
    }

    links = compute_rust_reachability(prod_files, test_files, cargo_manifests=manifests)
    assert links == (
        RustTestLink(
            production_path="crates/sub/src/auth.rs",
            test_path="crates/sub/src/foo_test.rs",
            confidence="high",
            reason="import_match",
        ),
    )

    # Even if `crates/sub/src/auth.rs` does NOT exist, `crate::auth` must NOT leak to root `src/auth.rs`!
    prod_without_sub_auth = [p for p in prod_files if p != "crates/sub/src/auth.rs"]
    links_no_leak = compute_rust_reachability(
        prod_without_sub_auth,
        {"crates/sub/src/foo_test.rs": test_files["crates/sub/src/foo_test.rs"]},
        cargo_manifests=manifests,
    )
    assert links_no_leak == ()


def test_super_mod_path_and_external_cfg_test_resolution() -> None:
    """Resolve `use super::*`, `super::super`, `mod`, `#[path = "..."]`, and `#[cfg(test)] mod`."""
    prod_texts = {
        "crates/core/src/lib.rs": "pub mod auth;\npub mod crypto;\n",
        "crates/core/src/auth.rs": "pub fn login() {}\n#[cfg(test)]\nmod auth_tests;\n",
        "crates/core/src/crypto/mod.rs": "pub mod sha;\n",
        "crates/core/src/crypto/sha.rs": "pub fn hash() {}\n",
    }
    test_files = {
        # External #[cfg(test)] mod using `super::*`
        "crates/core/src/auth/auth_tests.rs": "use super::*;\n#[test]\nfn ok() { login(); }\n",
        # Nested test climbing two levels via `super::super::auth`
        "crates/core/src/crypto/sha_test.rs": (
            "use super::sha::hash;\n"
            "use super::super::auth::login;\n"
            "#[test]\nfn nested() { hash(); login(); }\n"
        ),
        # Explicit #[path = "..."] mod declaration
        "crates/core/tests/path_harness.rs": (
            '#[path = "../src/crypto/sha.rs"]\nmod sha_direct;\n#[test]\nfn direct() {}\n'
        ),
    }

    links = compute_rust_reachability(
        prod_texts,
        test_files,
        rust_crates={"crates/core": "core-lib"},
    )
    by_test: dict[str, set[str]] = {}
    for lk in links:
        by_test.setdefault(lk.test_path, set()).add(lk.production_path)

    assert by_test["crates/core/src/auth/auth_tests.rs"] == {"crates/core/src/auth.rs"}
    assert by_test["crates/core/src/crypto/sha_test.rs"] == {
        "crates/core/src/auth.rs",
        "crates/core/src/crypto/sha.rs",
    }
    assert by_test["crates/core/tests/path_harness.rs"] == {"crates/core/src/crypto/sha.rs"}


def test_integration_tests_facade_reexports_and_ignoring_tests_common_helpers() -> None:
    """Integration tests resolve crate facades; `tests/common.rs` helper is ignored and never false-links."""
    manifests = {
        "Cargo.toml": '[package]\nname = "my-json"\n[lib]\nname = "my_json"\n',
    }
    prod_texts = {
        "src/lib.rs": "pub mod common;\npub mod de;\npub use crate::de::from_str;\n",
        "src/common.rs": "pub fn prod_common() {}\n",
        "src/de.rs": "pub fn from_str() {}\n",
    }
    test_files = {
        # Non-production test helper (no #[test] attributes)
        "tests/common.rs": "use my_json::de::from_str;\npub fn setup() { from_str(); }\n",
        "tests/helpers/db.rs": "use my_json::common::prod_common;\npub fn init() { prod_common(); }\n",
        # Real integration test importing helper `mod common; use common::setup;` + facade `my_json::from_str`
        "tests/integration.rs": (
            "mod common;\n"
            "use common::setup;\n"
            "use my_json::{from_str};\n"
            "#[test]\n"
            "fn end_to_end() { setup(); from_str(); }\n"
        ),
        # Integration test calling qualified path without `use`
        "tests/qualified.rs": (
            "#[test]\n"
            "fn direct_call() { my_json::de::from_str(); }\n"
        ),
    }

    links = compute_rust_reachability(prod_texts, test_files, cargo_manifests=manifests)
    test_sources_linked = {lk.test_path for lk in links}
    # Non-production test helpers must NOT appear as test link sources
    assert "tests/common.rs" not in test_sources_linked
    assert "tests/helpers/db.rs" not in test_sources_linked

    int_targets = {lk.production_path for lk in links if lk.test_path == "tests/integration.rs"}
    # `mod common; use common::setup;` must NEVER false-link to `src/common.rs`!
    assert "src/common.rs" not in int_targets
    # `use my_json::{from_str}` resolves through `pub use crate::de::from_str` to `src/de.rs` + `src/lib.rs`!
    assert {"src/de.rs", "src/lib.rs"} <= int_targets

    qual_targets = {lk.production_path for lk in links if lk.test_path == "tests/qualified.rs"}
    assert "src/de.rs" in qual_targets


def test_comments_nested_blocks_and_strings_produce_zero_false_links() -> None:
    """Line comments, nested `/* /* */ */`, raw/byte/C strings must never produce false reachability."""
    src = r'''
// use crate::auth;
// use my_crate::secret::leak;
/* outer comment
   /* nested comment with "unmatched quote and use my_crate::secret; */
   still in outer comment: use crate::auth; my_crate::auth::login();
*/
#[test]
fn literal_only() {
    let s1 = "use my_crate::auth; my_crate::secret::leak();";
    let s2 = r#"use crate::auth; my_crate::auth::login();"#;
    let s3 = br##"nested "# use my_crate::secret::leak;"##;
    let s4 = cr#"use my_crate::auth;"#;
    let ch = '"';
    let _ = (s1, s2, s3, s4, ch);
}
'''
    stripped = strip_rust_comments_and_strings(src)
    assert "use crate::auth" not in stripped
    assert "my_crate::secret" not in stripped
    assert "my_crate::auth" not in stripped
    assert "fn literal_only()" in stripped

    links = compute_rust_reachability(
        ["src/lib.rs", "src/auth.rs", "src/secret.rs"],
        {"tests/traps.rs": src, "src/traps_test.rs": src},
        rust_crates={"": "my_crate"},
    )
    assert links == ()


def test_parse_cargo_crates_from_manifests_respects_exclude_and_custom_lib() -> None:
    manifests = {
        "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/fixture-*"]\n',
        "crates/alpha/Cargo.toml": (
            '[package]\nname = "alpha-pkg"\n[lib]\nname = "alpha_custom"\npath = "custom_lib.rs"\n'
        ),
        "crates/fixture-ignored/Cargo.toml": '[package]\nname = "ignored-pkg"\n',
    }
    names, lib_paths = parse_cargo_crates_from_manifests(manifests)
    assert names == {"crates/alpha": "alpha_custom"}
    assert lib_paths == {"crates/alpha": "crates/alpha/custom_lib.rs"}


def test_accepts_preanalyzed_test_records_and_inline_self_links() -> None:
    prod_texts = {
        "src/lib.rs": "pub mod math;\n",
        "src/math.rs": "pub fn add(a: i32, b: i32) -> i32 { a + b }\n#[cfg(test)]\nmod t { #[test] fn ok() {} }\n",
    }
    pre = [analyze_rust_source("use demo::math::add;\n#[test]\nfn it() { add(1, 2); }\n", path="tests/it.rs")]
    links = compute_rust_reachability(
        list(prod_texts.keys()),
        pre,
        prod_texts=prod_texts,
        rust_crates={"": "demo"},
        include_inline_tests=True,
    )
    pairs = {(lk.production_path, lk.test_path, lk.reason) for lk in links}
    assert ("src/math.rs", "tests/it.rs", "import_match") in pairs
    assert ("src/math.rs", "src/math.rs", "inline_cfg_test") in pairs


def test_property_invariants_across_randomized_multicrate_workspaces() -> None:
    """Property tests: determinism, strict crate isolation, and comment/string non-interference."""
    rng = random.Random(20261228)
    crate_names = ["alpha", "beta", "gamma", "delta"]
    mod_names = ["auth", "store", "parser", "net", "common"]

    for _trial in range(25):
        manifests: dict[str, str] = {
            "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n',
        }
        prod_files: list[str] = []
        for cname in crate_names:
            manifests[f"crates/{cname}/Cargo.toml"] = f'[package]\nname = "{cname}-pkg"\n'
            prod_files.append(f"crates/{cname}/src/lib.rs")
            for m in mod_names:
                prod_files.append(f"crates/{cname}/src/{m}.rs")

        test_files: dict[str, str] = {}
        expected_owner_crate: dict[str, str] = {}
        for cname in crate_names:
            chosen_mod = rng.choice(mod_names)
            t_path = f"crates/{cname}/src/{chosen_mod}_unit_test.rs"
            test_files[t_path] = f"use crate::{chosen_mod};\n#[test]\nfn ok() {{}}\n"
            expected_owner_crate[t_path] = f"crates/{cname}"
            # Also add a non-test helper in tests/common.rs referencing another crate
            other = rng.choice([c for c in crate_names if c != cname])
            test_files[f"crates/{cname}/tests/common.rs"] = (
                f"use {other}_pkg::auth;\npub fn helper() {{}}\n"
            )

        base_links = compute_rust_reachability(prod_files, test_files, cargo_manifests=manifests)

        # Invariant 1: Permutation invariance (shuffling prod & test order yields identical links)
        shuffled_prod = list(prod_files)
        rng.shuffle(shuffled_prod)
        test_items = list(test_files.items())
        rng.shuffle(test_items)
        shuffled_links = compute_rust_reachability(
            shuffled_prod, dict(test_items), cargo_manifests=manifests
        )
        assert shuffled_links == base_links

        # Invariant 2: Strict crate isolation for intra-crate `crate::` tests
        for lk in base_links:
            if lk.test_path in expected_owner_crate:
                owner_prefix = expected_owner_crate[lk.test_path] + "/"
                assert lk.production_path.startswith(owner_prefix), (
                    f"Cross-crate leak: {lk.test_path} linked to {lk.production_path}"
                )

        # Invariant 3: Non-production `tests/common.rs` helpers never emit links
        assert all(not lk.test_path.endswith("/tests/common.rs") for lk in base_links)

        # Invariant 4: Comment & string literal non-interference
        noisy_tests: dict[str, str] = {}
        for tp, body in test_files.items():
            noise = (
                "// use beta_pkg::net;\n"
                "/* outer /* nested use gamma_pkg::parser; */ use delta_pkg::store; */\n"
                'const _NOISE: &str = r#"use alpha_pkg::auth; beta_pkg::store::get();"#;\n'
            )
            noisy_tests[tp] = noise + body
        noisy_links = compute_rust_reachability(prod_files, noisy_tests, cargo_manifests=manifests)
        assert noisy_links == base_links
