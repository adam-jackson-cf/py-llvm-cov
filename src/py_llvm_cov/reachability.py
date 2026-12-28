"""In-memory caller-supplied Rust static test-to-production reachability engine.

Designed for zero-disk-I/O consumers (such as ``enaible-analyzers``) that manage their
own repository walking and file caching while needing Rust-accurate reachability:

1. **Strict Cargo workspace crate boundaries**: parses caller-supplied ``Cargo.toml``
   manifests (and/or explicit ``rust_crates`` mappings) so ``crate::auth`` inside
   ``crates/sub/src/foo_test.rs`` resolves strictly inside ``crates/sub`` and never
   cross-links to another crate's ``src/auth.rs``.
2. **Full Rust module & import resolution**: resolves ``use super::*``, ``super::...``,
   ``self::...``, ``crate::...``, grouped ``use``/``pub use`` re-export facades,
   ``mod`` / ``#[path = "..."]`` declarations, qualified path references, and
   external integration tests under ``tests/*.rs`` while ignoring non-production
   test helper modules (e.g. ``tests/common.rs``, ``tests/common/mod.rs``,
   ``tests/helpers/*.rs``).
3. **Lexical comment & string stripping**: all import, ``mod``, and path scanning runs
   over ``tokenize_rust`` (which strips ``//``, nested ``/* /* */ */`` block comments,
   regular/raw/byte/C string literals, and char literals) so commented-out or literal
   text never creates false reachability links.
"""

from __future__ import annotations

import fnmatch
import posixpath
import tomllib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from py_llvm_cov.models import RustFileAnalysis, RustTestLink
from py_llvm_cov.rust_lexer import analyze_rust_source, tokenize_rust

_RUST_STD_ROOTS: frozenset[str] = frozenset({"std", "core", "alloc", "proc_macro", "test"})

# Common non-production test helper module names/directories inside Cargo `tests/`.
_TEST_HELPER_DIRS: frozenset[str] = frozenset(
    {
        "common",
        "helper",
        "helpers",
        "support",
        "shared",
        "util",
        "utils",
        "fixtures",
        "fixture",
        "test_utils",
        "test_helpers",
    }
)
_TEST_HELPER_STEMS: frozenset[str] = frozenset(
    {
        "common",
        "helper",
        "helpers",
        "support",
        "shared",
        "util",
        "utils",
        "test_utils",
        "test_helpers",
        "fixtures",
    }
)


def _norm_posix_rel(raw_path: str) -> str:
    """Normalize a caller-supplied repo-relative path to clean POSIX form."""
    cleaned = raw_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return ""
    return posixpath.normpath(cleaned)


def _resolve_contained_relative(base_file: str, rel_target: str) -> str | None:
    """Resolve *rel_target* relative to *base_file* without escaping repository root."""
    parent = posixpath.dirname(base_file)
    joined = posixpath.normpath(posixpath.join(parent, rel_target.replace("\\", "/")))
    if joined == ".." or joined.startswith("../") or joined.startswith("/"):
        return None
    return joined


def _parse_toml_safe(text: str) -> dict[str, Any]:
    try:
        parsed = tomllib.loads(text.lstrip("\ufeff"))
    except tomllib.TOMLDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def parse_cargo_crates_from_manifests(
    cargo_manifests: Mapping[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    """Parse in-memory ``Cargo.toml`` texts into ``(crate_dir_to_lib_name, crate_dir_to_lib_path)``.

    Respects root ``[workspace].exclude`` glob patterns when present and resolves
    ``[lib].name`` (defaulting to ``package.name.replace("-", "_")``) and ``[lib].path``
    (defaulting to ``<crate_dir>/src/lib.rs``).
    """
    norm_manifests = {_norm_posix_rel(k): v for k, v in cargo_manifests.items()}
    excluded_patterns: list[str] = []

    root_toml = norm_manifests.get("Cargo.toml")
    if root_toml is not None:
        root_data = _parse_toml_safe(root_toml)
        ws = root_data.get("workspace")
        if isinstance(ws, dict):
            raw_excl = ws.get("exclude")
            if isinstance(raw_excl, list):
                excluded_patterns = [str(p).strip("/") for p in raw_excl if isinstance(p, str)]

    crate_names: dict[str, str] = {}
    crate_lib_paths: dict[str, str] = {}

    for m_path, m_text in sorted(norm_manifests.items()):
        if PurePosixPath(m_path).name != "Cargo.toml":
            continue
        crate_dir = posixpath.dirname(m_path)
        if crate_dir == ".":
            crate_dir = ""
        if crate_dir and any(
            fnmatch.fnmatch(crate_dir, pat) or crate_dir.startswith(pat + "/")
            for pat in excluded_patterns
        ):
            continue
        data = _parse_toml_safe(m_text)
        pkg = data.get("package")
        if not isinstance(pkg, dict) or not isinstance(pkg.get("name"), str) or not pkg["name"]:
            continue
        pkg_name = pkg["name"]
        lib_name = pkg_name.replace("-", "_")
        lib_rel = "src/lib.rs"
        lib_sec = data.get("lib")
        if isinstance(lib_sec, dict):
            if isinstance(lib_sec.get("name"), str) and lib_sec["name"]:
                lib_name = lib_sec["name"].replace("-", "_")
            if isinstance(lib_sec.get("path"), str) and lib_sec["path"]:
                lib_rel = lib_sec["path"]

        crate_names[crate_dir] = lib_name.lower()
        lib_path = (
            posixpath.normpath(posixpath.join(crate_dir, lib_rel))
            if crate_dir
            else posixpath.normpath(lib_rel)
        )
        crate_lib_paths[crate_dir] = lib_path

    return crate_names, crate_lib_paths


def _split_crate_and_subpath(
    rel_path: str,
    crate_dirs_desc: Sequence[str],
    crate_lib_paths: Mapping[str, str],
) -> tuple[str, tuple[str, ...], str] | None:
    """Split a Rust file path into ``(crate_dir, subpath_parts_without_ext, kind)``.

    ``kind`` is ``"src"`` (inside crate source tree / custom lib path) or ``"tests"``
    (inside crate ``tests/`` directory).
    """
    # 1. Custom `[lib] path = "..."` (e.g. `lib.rs` at crate root instead of `src/lib.rs`).
    for c_dir, lib_p in crate_lib_paths.items():
        if rel_path == lib_p:
            return c_dir, ("lib",), "src"

    # 2. Match against known crate directories (longest prefix first).
    for c_dir in crate_dirs_desc:
        src_prefix = f"{c_dir}/src/" if c_dir else "src/"
        if rel_path.startswith(src_prefix):
            sub = PurePosixPath(rel_path[len(src_prefix) :]).with_suffix("").parts
            if sub:
                return c_dir, sub, "src"
        tests_prefix = f"{c_dir}/tests/" if c_dir else "tests/"
        if rel_path.startswith(tests_prefix):
            sub = PurePosixPath(rel_path[len(tests_prefix) :]).with_suffix("").parts
            if sub:
                return c_dir, sub, "tests"

    # 3. Fallback when manifests were not provided: split at the last `/src/` or `/tests/`.
    parts = PurePosixPath(rel_path).with_suffix("").parts
    if len(parts) < 2:
        return None
    for marker in ("src", "tests"):
        indices = [idx for idx, seg in enumerate(parts[:-1]) if seg == marker]
        if indices:
            idx = indices[-1]
            return "/".join(parts[:idx]), parts[idx + 1 :], marker
    return None


def _module_parts_for_src_subpath(sub_parts: tuple[str, ...]) -> tuple[str, ...]:
    """Convert a ``src/`` relative path tuple (without ``.rs``) into its Rust module path."""
    lowered = tuple(p.lower() for p in sub_parts)
    if lowered and lowered[-1] in ("mod", "lib", "main"):
        return lowered[:-1]
    return lowered


def _crate_ident(crate_dir: str, crate_map: Mapping[str, str]) -> str | None:
    if explicit := crate_map.get(crate_dir):
        return explicit.replace("-", "_").lower()
    if crate_dir:
        return crate_dir.rsplit("/", 1)[-1].replace("-", "_").lower()
    return None


def _extract_qualified_paths(source_text: str) -> set[tuple[str, ...]]:
    """Extract ``a::b::c`` qualified path chains from comment/string-stripped Rust tokens."""
    tokens = tokenize_rust(source_text)
    code_tokens = [
        t
        for t in tokens
        if t.kind
        not in (
            "doc_line_outer",
            "doc_line_inner",
            "doc_block_outer",
            "doc_block_inner",
            "string",
            "char",
        )
    ]
    paths: set[tuple[str, ...]] = set()
    n = len(code_tokens)
    i = 0
    while i < n:
        tok = code_tokens[i]
        if tok.kind == "ident" and i + 2 < n and code_tokens[i + 1].kind == "double_colon":
            chain = [tok.value.lower()]
            j = i + 1
            while j + 1 < n and code_tokens[j].kind == "double_colon" and code_tokens[j + 1].kind == "ident":
                chain.append(code_tokens[j + 1].value.lower())
                j += 2
            if len(chain) >= 2 and chain[0] not in _RUST_STD_ROOTS:
                paths.add(tuple(chain))
            i = j
            continue
        i += 1
    return paths


def _resolve_relative_use(
    raw_parts: Sequence[str],
    caller_mod_parts: tuple[str, ...],
    crate_mod_map: Mapping[str, list[str]],
    crate_reexports: Mapping[str, set[str]],
    *,
    is_glob: bool = False,
) -> set[str]:
    """Resolve ``crate::...``, ``super::...``, or ``self::...`` strictly within one crate."""
    if not raw_parts:
        return set()

    head = raw_parts[0]
    if head == "crate":
        base: list[str] = []
        rem = [p for p in raw_parts[1:] if p not in ("crate", "super", "self")]
    else:
        base = list(caller_mod_parts)
        idx = 0
        while idx < len(raw_parts) and raw_parts[idx] in ("super", "self"):
            if raw_parts[idx] == "super":
                if not base:
                    # Climbing above crate root is invalid; never escape into another crate.
                    return set()
                base.pop()
            idx += 1
        rem = [p for p in raw_parts[idx:] if p not in ("crate", "super", "self")]

    hits: set[str] = set()

    # Handle `use super::*;` / `use crate::*;` / `use self::*;`
    if not rem:
        target_key = "::".join(base)
        if target_key in crate_mod_map:
            hits.update(crate_mod_map[target_key])
        if is_glob and head == "crate" and "*" in crate_reexports:
            hits.update(crate_reexports["*"])
        return hits

    # 1. Direct module prefix match: longest match from full down to parent module.
    #    Example: `use crate::auth::verify;` -> tries `auth::verify` then `auth`.
    full = [*base, *rem]
    floor = len(base) if len(rem) <= 1 else len(base) + 1
    for end in range(len(full), floor - 1, -1):
        cand_key = "::".join(full[:end])
        if cand_key in crate_mod_map:
            hits.update(crate_mod_map[cand_key])
            return hits

    # 2. Crate root `pub use` re-export lookup (e.g. `use crate::from_str;` where
    #    `src/lib.rs` has `pub use crate::de::from_str;`).
    if not base and rem:
        sym = rem[0]
        if sym in crate_reexports:
            hits.update(crate_reexports[sym])
        elif is_glob and "*" in crate_reexports:
            hits.update(crate_reexports["*"])

    # 3. `use super::Symbol;` where `Symbol` is defined in parent module `base` (e.g. `src/lib.rs`
    #    or `src/auth.rs`)!
    if not hits and head in ("super", "self"):
        parent_key = "::".join(base)
        if parent_key in crate_mod_map:
            hits.update(crate_mod_map[parent_key])

    return hits


def _resolve_mod_subfile(
    declaring_file: str,
    mod_name: str,
    explicit_path: str | None,
    candidate_files: set[str],
) -> str | None:
    """Resolve ``mod <name>;`` or ``#[path = "..."] mod <name>;`` against *candidate_files*."""
    if explicit_path:
        resolved = _resolve_contained_relative(declaring_file, explicit_path)
        if resolved and resolved in candidate_files:
            return resolved
        parent_dir = posixpath.dirname(declaring_file)
        stem = PurePosixPath(declaring_file).stem
        if stem not in ("lib", "main", "mod"):
            alt = _resolve_contained_relative(
                posixpath.join(parent_dir, stem, "mod.rs"), explicit_path
            )
            if alt and alt in candidate_files:
                return alt
        return None

    parent_dir = posixpath.dirname(declaring_file)
    base_name = posixpath.basename(declaring_file)
    stem = base_name[:-3] if base_name.endswith(".rs") else base_name

    candidates: list[str] = []
    if base_name in ("lib.rs", "main.rs", "mod.rs"):
        candidates.append(posixpath.join(parent_dir, f"{mod_name}.rs"))
        candidates.append(posixpath.join(parent_dir, mod_name, "mod.rs"))
    else:
        candidates.append(posixpath.join(parent_dir, stem, f"{mod_name}.rs"))
        candidates.append(posixpath.join(parent_dir, stem, mod_name, "mod.rs"))
        candidates.append(posixpath.join(parent_dir, f"{mod_name}.rs"))
        candidates.append(posixpath.join(parent_dir, mod_name, "mod.rs"))

    for cand in candidates:
        norm = posixpath.normpath(cand)
        if norm in candidate_files:
            return norm
    return None


def _is_non_test_helper_file(
    test_path: str,
    test_split: tuple[str, tuple[str, ...], str] | None,
    analysis: RustFileAnalysis,
    referenced_as_test_mod: set[str],
) -> bool:
    """Return True if *test_path* is a non-production test helper (e.g. ``tests/common.rs``)."""
    if test_split is None or test_split[2] != "tests":
        return False

    # A file with real `#[test]` / `#[tokio::test]` / `rgtest!` attributes IS a test file.
    if analysis.test_attr_count > 0 or "rgtest" in analysis.macro_harnesses:
        return False

    # Referenced via `mod common;` / `mod helpers;` by another integration test in `tests/`.
    if test_path in referenced_as_test_mod:
        return True

    sub_parts = tuple(p.lower() for p in test_split[1])
    if not sub_parts:
        return False

    # Nested helper directories (`tests/common/mod.rs`, `tests/helpers/db.rs`, etc.)
    if len(sub_parts) >= 2:
        if sub_parts[0] in _TEST_HELPER_DIRS:
            return True
        # Cargo only treats `tests/<dir>/main.rs` as an integration test root; other nested
        # files without `#[test]` are helper submodules.
        if sub_parts[-1] != "main":
            return True

    # Top-level helper files (`tests/common.rs`, `tests/helpers.rs`, `tests/support.rs`)
    return len(sub_parts) == 1 and sub_parts[0] in _TEST_HELPER_STEMS


def compute_rust_reachability(
    prod_files: Sequence[str] | Mapping[str, str],
    test_files: Mapping[str, str] | Sequence[RustFileAnalysis],
    *,
    prod_texts: Mapping[str, str] | None = None,
    cargo_manifests: Mapping[str, str] | None = None,
    rust_crates: Mapping[str, str] | None = None,
    include_inline_tests: bool = False,
    include_facade_reexports: bool = True,
) -> tuple[RustTestLink, ...]:
    """Compute Rust static test-to-production reachability completely in memory (zero disk I/O).

    Args:
        prod_files: Sequence of repo-relative POSIX ``.rs`` production paths OR a
            ``{rel_path: source_text}`` mapping of production Rust files.
        test_files: ``{rel_path: source_text}`` mapping of test Rust files OR a sequence
            of pre-analyzed ``RustFileAnalysis`` objects.
        prod_texts: Optional ``{rel_path: source_text}`` mapping when *prod_files* is a
            sequence of paths; enables ``pub use`` facade re-export traversal, external
            ``#[cfg(test)] mod ...;`` reverse-linking, and optional inline test links.
        cargo_manifests: Optional ``{manifest_rel_path: toml_text}`` mapping for root and
            workspace member ``Cargo.toml`` files.
        rust_crates: Optional ``{crate_dir: crate_name}`` override/supplement mapping
            (e.g. ``{"": "my_app", "crates/sub": "sub_crate"}``).
        include_inline_tests: If True, also emit self-links (``production_path == test_path``,
            ``reason="inline_cfg_test"``) for production files containing inline tests when
            source text is available.
        include_facade_reexports: If True (default), follow ``pub use`` re-exports in crate
            ``lib.rs`` and submodules so integration tests importing ``my_crate::Symbol``
            reach the underlying defining module.

    Returns:
        Deterministic sorted tuple of ``RustTestLink`` records.
    """
    # 1. Normalize caller-supplied production and test inputs.
    prod_source_map: dict[str, str] = {}
    if isinstance(prod_files, Mapping):
        rs_prod = sorted(
            _norm_posix_rel(p) for p in prod_files if _norm_posix_rel(p).endswith(".rs")
        )
        for p, txt in prod_files.items():
            np = _norm_posix_rel(p)
            if np.endswith(".rs"):
                prod_source_map[np] = txt
    else:
        rs_prod = sorted(
            {_norm_posix_rel(p) for p in prod_files if _norm_posix_rel(p).endswith(".rs")}
        )
    if prod_texts is not None:
        for p, txt in prod_texts.items():
            np = _norm_posix_rel(p)
            if np.endswith(".rs"):
                prod_source_map[np] = txt

    test_analyses: dict[str, RustFileAnalysis] = {}
    test_source_map: dict[str, str] = {}
    if isinstance(test_files, Mapping):
        for p, txt in test_files.items():
            np = _norm_posix_rel(p)
            if not np.endswith(".rs"):
                continue
            cleaned = txt.lstrip("\ufeff")
            test_source_map[np] = cleaned
            test_analyses[np] = analyze_rust_source(cleaned, path=np)
    else:
        for item in test_files:
            np = _norm_posix_rel(item.path)
            if np.endswith(".rs"):
                test_analyses[np] = item

    if not rs_prod or (not test_analyses and not include_inline_tests):
        return ()

    # Exclude any `tests/` paths from ever being treated as production targets.
    prod_set: set[str] = set(rs_prod)
    test_set: set[str] = set(test_analyses.keys())

    # 2. Build crate boundary map from Cargo manifests + explicit rust_crates overrides.
    crate_names: dict[str, str] = {}
    crate_lib_paths: dict[str, str] = {}
    if cargo_manifests:
        m_names, m_libs = parse_cargo_crates_from_manifests(cargo_manifests)
        crate_names.update(m_names)
        crate_lib_paths.update(m_libs)
    if rust_crates:
        for raw_dir, raw_name in rust_crates.items():
            nd = _norm_posix_rel(raw_dir)
            if nd == ".":
                nd = ""
            if raw_name:
                crate_names[nd] = raw_name.replace("-", "_").lower()

    # Sort crate directories longest-first so nested workspace crates match before root `""`.
    crate_dirs_desc = sorted(
        set(crate_names.keys()) | set(crate_lib_paths.keys()),
        key=lambda d: (-len(d), d),
    )

    # 3. Index production files strictly per crate directory AND by crate identifier.
    by_crate_rel: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    by_crate_ident_mod: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    crate_ident_to_dirs: dict[str, list[str]] = defaultdict(list)
    crate_lib_file_by_dir: dict[str, str] = {}
    prod_splits: dict[str, tuple[str, tuple[str, ...], str]] = {}

    for fp in rs_prod:
        split = _split_crate_and_subpath(fp, crate_dirs_desc, crate_lib_paths)
        if split is None or split[2] != "src":
            continue
        prod_splits[fp] = split
        c_dir, sub_parts, _ = split
        mod_parts = _module_parts_for_src_subpath(sub_parts)
        mod_key = "::".join(mod_parts)
        by_crate_rel[c_dir][mod_key].append(fp)
        if not mod_parts and (
            fp == crate_lib_paths.get(c_dir) or PurePosixPath(fp).name == "lib.rs"
        ):
            crate_lib_file_by_dir[c_dir] = fp

        c_ident = _crate_ident(c_dir, crate_names)
        if c_ident:
            if c_dir not in crate_ident_to_dirs[c_ident]:
                crate_ident_to_dirs[c_ident].append(c_dir)
            by_crate_ident_mod[c_ident][mod_key].append(fp)

    # 4. Lex available production sources for `pub use` re-exports, `mod` declarations,
    #    and external `#[cfg(test)] mod <name>;` links.
    prod_analyses: dict[str, RustFileAnalysis] = {}
    crate_reexports: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    ext_test_mod_to_parents: dict[str, set[str]] = defaultdict(set)

    all_known_rs = prod_set | test_set
    for fp, src in prod_source_map.items():
        if fp not in prod_set:
            continue
        pa = analyze_rust_source(src.lstrip("\ufeff"), path=fp)
        prod_analyses[fp] = pa

        for decl in pa.mod_declarations:
            target = _resolve_mod_subfile(fp, decl.name, decl.explicit_path, all_known_rs)
            if target is not None and decl.is_cfg_test:
                ext_test_mod_to_parents[target].add(fp)

        if not include_facade_reexports:
            continue
        split = prod_splits.get(fp)
        if split is None:
            continue
        c_dir = split[0]
        c_mod_map = by_crate_rel.get(c_dir, {})
        c_ident = _crate_ident(c_dir, crate_names)
        for u in pa.uses:
            if not u.is_pub:
                continue
            parts = [p.lower() for p in u.path.split("::") if p and p != "*"]
            if not parts:
                continue
            if parts[0] in ("crate", "self") or (c_ident and parts[0] == c_ident):
                rel_parts = parts[1:]
            else:
                rel_parts = parts
            target_files: list[str] = []
            for k in range(len(rel_parts), 0, -1):
                cand = "::".join(rel_parts[:k])
                if cand in c_mod_map:
                    target_files = c_mod_map[cand]
                    break
            if not target_files:
                continue
            if u.is_glob:
                crate_reexports[c_dir]["*"].update(target_files)
            else:
                exported = (u.alias or (rel_parts[-1] if rel_parts else "")).lower()
                if exported:
                    crate_reexports[c_dir][exported].update(target_files)

    # 5. Identify local `mod <helper>;` declarations inside `tests/` so helper files
    #    (e.g. `tests/common.rs`, `tests/common/mod.rs`) are never misread as standalone tests
    #    or cross-linked to a production `src/common.rs`.
    test_splits: dict[str, tuple[str, tuple[str, ...], str] | None] = {
        tp: _split_crate_and_subpath(tp, crate_dirs_desc, crate_lib_paths) for tp in test_analyses
    }
    referenced_test_helpers: set[str] = set()
    test_local_mod_names: dict[str, set[str]] = defaultdict(set)

    for tp, ta in test_analyses.items():
        tsplit = test_splits[tp]
        for decl in ta.mod_declarations:
            target = _resolve_mod_subfile(tp, decl.name, decl.explicit_path, test_set)
            if target is not None and target != tp:
                test_local_mod_names[tp].add(decl.name.lower())
                if tsplit is not None and tsplit[2] == "tests":
                    referenced_test_helpers.add(target)

    # 6. Resolve reachability links for every qualifying test file.
    link_map: dict[tuple[str, str], tuple[str, str]] = {}

    def _record_link(prod_fp: str, test_fp: str, confidence: str, reason: str) -> None:
        if prod_fp not in prod_set:
            return
        key = (prod_fp, test_fp)
        prev = link_map.get(key)
        if prev is None or (prev[0] == "medium" and confidence == "high"):
            link_map[key] = (confidence, reason)

    for tp in sorted(test_analyses.keys()):
        ta = test_analyses[tp]
        tsplit = test_splits[tp]

        # Skip non-production test helper modules under `tests/` (e.g. `tests/common.rs`).
        if _is_non_test_helper_file(tp, tsplit, ta, referenced_test_helpers):
            continue

        local_mods = test_local_mod_names.get(tp, set())

        # 6a. Reverse-link external `#[cfg(test)] mod <tp>;` back to declaring production file(s).
        for parent_prod in sorted(ext_test_mod_to_parents.get(tp, set())):
            _record_link(parent_prod, tp, "high", "external_cfg_test_mod")

        # 6b. Explicit `mod` declarations in test file pointing to a production file (`#[path = "..."]`).
        for decl in ta.mod_declarations:
            if decl.explicit_path:
                resolved_p = _resolve_contained_relative(tp, decl.explicit_path)
                if resolved_p and resolved_p in prod_set:
                    _record_link(resolved_p, tp, "high", "mod_path_match")
            else:
                resolved_mod = _resolve_mod_subfile(tp, decl.name, None, prod_set)
                if resolved_mod and resolved_mod in prod_set:
                    # Only link if in the same crate directory.
                    p_split = prod_splits.get(resolved_mod)
                    if tsplit is not None and p_split is not None and tsplit[0] == p_split[0]:
                        _record_link(resolved_mod, tp, "high", "mod_match")

        # 6c. Resolve all `use` statements (comments & strings already stripped by `tokenize_rust`).
        for u in ta.uses:
            raw_parts = [p.lower() for p in u.path.split("::") if p and p != "*"]
            if not raw_parts:
                continue
            head = raw_parts[0]
            if head in _RUST_STD_ROOTS:
                continue

            # Ignore imports referring to a local test helper module (`mod common; use common::...;`).
            if head in local_mods:
                continue

            # Relative intra-crate imports (`crate::`, `super::`, `self::`)
            if head in ("crate", "super", "self"):
                if tsplit is None or tsplit[2] != "src":
                    # `crate::` / `super::` inside `tests/*.rs` refers to the integration test
                    # crate itself (e.g. `tests/common.rs`), NEVER a production `src/` file!
                    continue
                c_dir, sub_parts, _ = tsplit
                test_crate_mods = by_crate_rel.get(c_dir)
                if not test_crate_mods:
                    continue
                caller_mod = _module_parts_for_src_subpath(sub_parts)
                targets = _resolve_relative_use(
                    raw_parts,
                    caller_mod,
                    test_crate_mods,
                    crate_reexports.get(c_dir, {}),
                    is_glob=u.is_glob,
                )
                for target_fp in sorted(targets):
                    _record_link(target_fp, tp, "high", "import_match")
                continue

            # External / crate-qualified imports (`use my_crate::auth::verify;` or `use my_crate::from_str;`)
            if head not in crate_ident_to_dirs:
                continue
            tail = raw_parts[1:]
            mod_map_for_ident = by_crate_ident_mod.get(head, {})
            matched_specific = False

            for end in range(len(tail), 0, -1):
                mod_key = "::".join(tail[:end])
                if mod_key in mod_map_for_ident:
                    for target_fp in mod_map_for_ident[mod_key]:
                        _record_link(target_fp, tp, "high", "import_match")
                    matched_specific = True
                    break

            # Follow `pub use` re-exports on the target crate's facade.
            if include_facade_reexports:
                for target_c_dir in crate_ident_to_dirs[head]:
                    reexp = crate_reexports.get(target_c_dir, {})
                    if tail and tail[0] in reexp:
                        for target_fp in reexp[tail[0]]:
                            _record_link(target_fp, tp, "high", "facade_reexport")
                        matched_specific = True
                    elif u.is_glob and "*" in reexp:
                        for target_fp in reexp["*"]:
                            _record_link(target_fp, tp, "high", "facade_reexport")
                        matched_specific = True

            # Link target crate's `lib.rs` (crate root) when the crate itself is imported.
            for target_c_dir in crate_ident_to_dirs[head]:
                lib_fp = crate_lib_file_by_dir.get(target_c_dir)
                if lib_fp and (not matched_specific or not tail):
                    _record_link(lib_fp, tp, "high", "import_match")
                elif lib_fp and tail:
                    # Also record crate root facade entry when a symbol from root is used.
                    _record_link(lib_fp, tp, "high", "import_match")

        # 6d. Comment/string-stripped qualified path calls (e.g. `my_crate::auth::login()`
        #     written without an explicit `use` statement in `tests/*.rs`!).
        src_text = test_source_map.get(tp)
        if src_text:
            for chain in _extract_qualified_paths(src_text):
                head = chain[0]
                if head in local_mods:
                    continue
                if head in ("crate", "super", "self"):
                    if tsplit is None or tsplit[2] != "src":
                        continue
                    c_dir, sub_parts, _ = tsplit
                    qual_crate_mods = by_crate_rel.get(c_dir)
                    if not qual_crate_mods:
                        continue
                    caller_mod = _module_parts_for_src_subpath(sub_parts)
                    for target_fp in _resolve_relative_use(
                        chain,
                        caller_mod,
                        qual_crate_mods,
                        crate_reexports.get(c_dir, {}),
                    ):
                        _record_link(target_fp, tp, "high", "qualified_path_match")
                elif head in crate_ident_to_dirs:
                    tail = list(chain[1:])
                    mod_map_for_ident = by_crate_ident_mod.get(head, {})
                    matched_q = False
                    for end in range(len(tail), 0, -1):
                        mod_key = "::".join(tail[:end])
                        if mod_key in mod_map_for_ident:
                            for target_fp in mod_map_for_ident[mod_key]:
                                _record_link(target_fp, tp, "high", "qualified_path_match")
                            matched_q = True
                            break
                    if include_facade_reexports and tail:
                        for target_c_dir in crate_ident_to_dirs[head]:
                            reexp = crate_reexports.get(target_c_dir, {})
                            if tail[0] in reexp:
                                for target_fp in reexp[tail[0]]:
                                    _record_link(target_fp, tp, "high", "facade_reexport")
                                matched_q = True
                    if not matched_q:
                        for target_c_dir in crate_ident_to_dirs[head]:
                            lib_fp = crate_lib_file_by_dir.get(target_c_dir)
                            if lib_fp:
                                _record_link(lib_fp, tp, "high", "qualified_path_match")

    # 7. Optional inline `#[cfg(test)]` self-links on production files.
    if include_inline_tests:
        for fp, pa in sorted(prod_analyses.items()):
            if pa.has_inline_tests:
                _record_link(fp, fp, "high", "inline_cfg_test")

    return tuple(
        RustTestLink(
            production_path=prod_fp,
            test_path=test_fp,
            confidence=conf,  # type: ignore[arg-type]
            reason=reason,
        )
        for (prod_fp, test_fp), (conf, reason) in sorted(link_map.items())
    )
