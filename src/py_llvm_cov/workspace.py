"""Cargo workspace/crate graph, grouped ``use``/``pub use`` resolution, and Rust file classification."""

from __future__ import annotations

import os
import posixpath
import tomllib
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from py_llvm_cov.models import (
    CargoCrate,
    CargoTarget,
    CargoWorkspace,
    FileRole,
    ParadigmInventory,
    ReachabilityEvidence,
    ReachabilityKind,
    RustFileAnalysis,
)
from py_llvm_cov.rust_lexer import analyze_rust_source

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "target",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
)

# Non-production fixture / corpus directory patterns (e.g. ruff's resources/{corpus,valid}/ & truth/).
_FIXTURE_PATH_PAIRS: tuple[tuple[str, str], ...] = (
    ("resources", "corpus"),
    ("resources", "valid"),
    ("resources", "invalid"),
    ("resources", "test"),
    ("resources", "mdtest"),
)
_FIXTURE_DIR_NAMES: frozenset[str] = frozenset(
    {
        "truth",
        "fixtures",
        "testdata",
        "test_data",
        "test-data",
        "snapshots",
        "corpus",
        "fuzz",
    }
)
_TRYBUILD_DIR_NAMES: frozenset[str] = frozenset(
    {
        "ui",
        "ui-fail",
        "ui-pass",
        "compile_fail",
        "compile-fail",
        "compile_pass",
        "compile-pass",
        "trybuild",
    }
)


def _norm_rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _parse_manifest_toml(manifest_path: Path) -> dict[str, Any]:
    try:
        raw = tomllib.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _parse_crate(manifest_path: Path, repo_root: Path) -> CargoCrate | None:
    data = _parse_manifest_toml(manifest_path)
    pkg = data.get("package")
    if not isinstance(pkg, dict) or not pkg.get("name"):
        return None

    crate_dir = manifest_path.parent
    rel_dir = _norm_rel(crate_dir, repo_root)
    if rel_dir == ".":
        rel_dir = ""
    rel_manifest = _norm_rel(manifest_path, repo_root)
    pkg_name = str(pkg["name"])

    # Library target
    lib_cfg = data.get("lib")
    lib_name = pkg_name.replace("-", "_")
    lib_path: str | None = None
    targets: list[CargoTarget] = []

    if isinstance(lib_cfg, dict):
        if lib_cfg.get("name"):
            lib_name = str(lib_cfg["name"]).replace("-", "_")
        raw_lib_path = str(lib_cfg.get("path", "src/lib.rs"))
        cand = crate_dir / raw_lib_path
        if cand.is_file():
            lib_path = _norm_rel(cand, repo_root)
            targets.append(CargoTarget(kind="lib", name=lib_name, path=lib_path))
    else:
        default_lib = crate_dir / "src" / "lib.rs"
        if default_lib.is_file():
            lib_path = _norm_rel(default_lib, repo_root)
            targets.append(CargoTarget(kind="lib", name=lib_name, path=lib_path))

    # Explicit [[bin]], [[test]], [[bench]], [[example]]
    kind_map: tuple[tuple[str, str], ...] = (
        ("bin", "bin"),
        ("test", "test"),
        ("bench", "bench"),
        ("example", "example"),
    )
    seen_targets: set[tuple[str, str]] = {(t.kind, t.path) for t in targets}

    for section_key, kind in kind_map:
        items = data.get(section_key)
        if isinstance(items, list):
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                t_name = str(entry.get("name", ""))
                t_path_raw = entry.get("path")
                if isinstance(t_path_raw, str):
                    cand = crate_dir / t_path_raw
                elif kind == "bin":
                    cand = crate_dir / "src" / "bin" / f"{t_name}.rs"
                elif kind == "test":
                    cand = crate_dir / "tests" / f"{t_name}.rs"
                elif kind == "bench":
                    cand = crate_dir / "benches" / f"{t_name}.rs"
                else:
                    cand = crate_dir / "examples" / f"{t_name}.rs"
                if cand.is_file():
                    rel_p = _norm_rel(cand, repo_root)
                    if (kind, rel_p) not in seen_targets:
                        seen_targets.add((kind, rel_p))
                        targets.append(
                            CargoTarget(
                                kind=kind,  # type: ignore[arg-type]
                                name=t_name or cand.stem,
                                path=rel_p,
                            )
                        )

    # Cargo auto-discovery defaults (unless disabled by `auto* = false`)
    if pkg.get("autobins", True) is not False:
        main_rs = crate_dir / "src" / "main.rs"
        if main_rs.is_file():
            rel_p = _norm_rel(main_rs, repo_root)
            if ("bin", rel_p) not in seen_targets:
                seen_targets.add(("bin", rel_p))
                targets.append(CargoTarget(kind="bin", name=pkg_name, path=rel_p))
        bin_dir = crate_dir / "src" / "bin"
        if bin_dir.is_dir():
            for p in sorted(bin_dir.iterdir()):
                cand = p / "main.rs" if p.is_dir() else p
                if cand.is_file() and cand.suffix == ".rs":
                    rel_p = _norm_rel(cand, repo_root)
                    if ("bin", rel_p) not in seen_targets:
                        seen_targets.add(("bin", rel_p))
                        targets.append(CargoTarget(kind="bin", name=p.stem, path=rel_p))

    for auto_key, folder, kind in (
        ("autotests", "tests", "test"),
        ("autobenches", "benches", "bench"),
        ("autoexamples", "examples", "example"),
    ):
        if pkg.get(auto_key, True) is False:
            continue
        sub = crate_dir / folder
        if not sub.is_dir():
            continue
        for p in sorted(sub.iterdir()):
            cand = p / "main.rs" if p.is_dir() else p
            if cand.is_file() and cand.suffix == ".rs":
                rel_p = _norm_rel(cand, repo_root)
                if (kind, rel_p) not in seen_targets:
                    seen_targets.add((kind, rel_p))
                    targets.append(
                        CargoTarget(
                            kind=kind,  # type: ignore[arg-type]
                            name=p.stem,
                            path=rel_p,
                        )
                    )

    deps_raw = data.get("dependencies")
    dev_deps_raw = data.get("dev-dependencies")
    deps = (
        tuple(sorted(str(k).replace("-", "_") for k in deps_raw))
        if isinstance(deps_raw, dict)
        else ()
    )
    dev_deps = (
        tuple(sorted(str(k).replace("-", "_") for k in dev_deps_raw))
        if isinstance(dev_deps_raw, dict)
        else ()
    )

    return CargoCrate(
        name=pkg_name,
        lib_name=lib_name,
        manifest_path=rel_manifest,
        root_dir=rel_dir,
        lib_path=lib_path,
        targets=tuple(targets),
        dependencies=deps,
        dev_dependencies=dev_deps,
    )


def load_cargo_workspace(repo_root: Path) -> CargoWorkspace:
    """Parse root and member ``Cargo.toml`` manifests for a Cargo package or workspace."""
    root = repo_root.resolve()
    root_manifest = root / "Cargo.toml"
    crates: list[CargoCrate] = []
    seen_manifests: set[Path] = set()
    excluded_patterns: list[str] = []
    is_workspace = False

    if root_manifest.is_file():
        root_data = _parse_manifest_toml(root_manifest)
        ws_sec = root_data.get("workspace")
        if isinstance(ws_sec, dict):
            is_workspace = True
            raw_excludes = ws_sec.get("exclude") or []
            excluded_dirs: set[Path] = set()
            if isinstance(raw_excludes, list):
                for pat in raw_excludes:
                    pat_str = str(pat)
                    excluded_patterns.append(pat_str)
                    for matched in root.glob(pat_str):
                        excluded_dirs.add(matched.resolve())

            raw_members = ws_sec.get("members") or []
            if isinstance(raw_members, list):
                for pat in raw_members:
                    for member_dir in sorted(root.glob(str(pat))):
                        if not member_dir.is_dir():
                            continue
                        resolved_member = member_dir.resolve()
                        if resolved_member in excluded_dirs:
                            continue
                        m_toml = resolved_member / "Cargo.toml"
                        if m_toml.is_file() and m_toml not in seen_manifests:
                            seen_manifests.add(m_toml)
                            crate = _parse_crate(m_toml, root)
                            if crate is not None:
                                crates.append(crate)

        # Root manifest may also be a package (non-virtual workspace or single crate).
        if root_manifest.resolve() not in seen_manifests:
            root_crate = _parse_crate(root_manifest.resolve(), root)
            if root_crate is not None:
                seen_manifests.add(root_manifest.resolve())
                crates.append(root_crate)

    # Also discover standalone nested Cargo.toml manifests in subdirectories not in workspace
    # (e.g. auxiliary crates or sub-workspaces, excluding target/fixture trees).
    if not crates:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            if "Cargo.toml" in filenames:
                m_path = (Path(dirpath) / "Cargo.toml").resolve()
                if m_path not in seen_manifests:
                    seen_manifests.add(m_path)
                    crate = _parse_crate(m_path, root)
                    if crate is not None:
                        crates.append(crate)

    crates.sort(key=lambda c: (c.root_dir, c.name))
    return CargoWorkspace(
        root=str(root),
        is_workspace=is_workspace,
        crates=tuple(crates),
        excluded_patterns=tuple(excluded_patterns),
    )


def _match_owning_crate(rel_path: str, crates: tuple[CargoCrate, ...]) -> CargoCrate | None:
    """Return the deepest ``CargoCrate`` whose ``root_dir`` contains *rel_path*."""
    best: CargoCrate | None = None
    best_len = -1
    for c in crates:
        if not c.root_dir:
            if best_len < 0:
                best = c
                best_len = 0
        elif (
            (rel_path == c.root_dir or rel_path.startswith(c.root_dir + "/"))
            and len(c.root_dir) > best_len
        ):
            best = c
            best_len = len(c.root_dir)
    return best


def _resolve_mod_file(
    declaring_file: str,
    mod_name: str,
    explicit_path: str | None,
    all_rs_files: set[str],
) -> str | None:
    """Resolve ``mod foo;`` (or ``#[path = "..."] mod foo;``) to a repo-relative ``.rs`` path."""
    parent_dir = posixpath.dirname(declaring_file)
    base_name = posixpath.basename(declaring_file)
    stem = base_name[:-3] if base_name.endswith(".rs") else base_name

    if explicit_path:
        joined = posixpath.normpath(posixpath.join(parent_dir, explicit_path))
        if joined in all_rs_files:
            return joined
        if stem not in ("lib", "main", "mod"):
            alt = posixpath.normpath(posixpath.join(parent_dir, stem, explicit_path))
            if alt in all_rs_files:
                return alt
        return None

    candidates: list[str] = []
    if base_name in ("lib.rs", "main.rs", "mod.rs"):
        candidates.append(posixpath.join(parent_dir, f"{mod_name}.rs"))
        candidates.append(posixpath.join(parent_dir, mod_name, "mod.rs"))
    else:
        # Rust 2018+ non-mod.rs submodule convention: `foo.rs` -> `foo/bar.rs` or `foo/bar/mod.rs`
        candidates.append(posixpath.join(parent_dir, stem, f"{mod_name}.rs"))
        candidates.append(posixpath.join(parent_dir, stem, mod_name, "mod.rs"))
        # Fallback sibling (sometimes used with `#[path]` or integration test helpers)
        candidates.append(posixpath.join(parent_dir, f"{mod_name}.rs"))
        candidates.append(posixpath.join(parent_dir, mod_name, "mod.rs"))

    for cand in candidates:
        norm = posixpath.normpath(cand)
        if norm in all_rs_files:
            return norm
    return None


def _is_fixture_or_corpus_path(rel_path: str) -> tuple[bool, str]:
    parts = [p.lower() for p in rel_path.split("/")]
    dir_parts = parts[:-1]
    for a, b in _FIXTURE_PATH_PAIRS:
        for idx in range(len(dir_parts) - 1):
            if dir_parts[idx] == a and dir_parts[idx + 1] == b:
                return True, f"fixture_dir:{a}/{b}"
    for d in dir_parts:
        if d in _FIXTURE_DIR_NAMES:
            # Never misclassify a real Rust crate `src/` module unless inside resources/tests/etc.
            if (
                "src" in dir_parts
                and dir_parts.index("src") < dir_parts.index(d)
                and d not in ("truth", "corpus", "fixtures", "testdata")
            ):
                continue
            return True, f"fixture_dir:{d}"
    return False, ""


@dataclass(frozen=True)
class RepoStaticAnalysis:
    """Complete static workspace, classification, and reachability result for a Rust repo."""

    workspace: CargoWorkspace
    file_roles: dict[str, tuple[FileRole, str]]
    file_crates: dict[str, str | None]
    rust_analyses: dict[str, RustFileAnalysis]
    reachability: dict[str, ReachabilityEvidence]
    paradigms: ParadigmInventory
    all_repo_files: set[str]


def analyze_rust_workspace(repo_root: Path) -> RepoStaticAnalysis:
    """Walk *repo_root*, lex all Rust files, classify roles, and compute categorical reachability."""
    root = repo_root.resolve()
    workspace = load_cargo_workspace(root)
    crates = workspace.crates

    # Pre-index explicit Cargo targets.
    bench_target_paths: set[str] = set()
    example_target_paths: set[str] = set()
    test_target_paths: set[str] = set()
    for c in crates:
        for t in c.targets:
            if t.kind == "bench":
                bench_target_paths.add(t.path)
            elif t.kind == "example":
                example_target_paths.add(t.path)
            elif t.kind == "test":
                test_target_paths.add(t.path)

    # Walk repository once collecting `.rs`, `.slt`, `.snap`, `.stderr`, and mdtest `.md` files.
    rs_files: list[str] = []
    slt_files: list[str] = []
    snap_files: list[str] = []
    mdtest_files: list[str] = []
    stderr_stems: set[str] = set()
    all_repo_files: set[str] = set()

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        rel_dir = os.path.relpath(dirpath, root).replace("\\", "/")
        if rel_dir == ".":
            rel_dir = ""
        for fname in sorted(filenames):
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            all_repo_files.add(rel)
            lower = fname.lower()
            if lower.endswith(".rs"):
                rs_files.append(rel)
            elif lower.endswith(".slt"):
                slt_files.append(rel)
            elif lower.endswith(".snap"):
                snap_files.append(rel)
            elif lower.endswith(".stderr"):
                stderr_stems.add(rel[:-7])
            elif lower.endswith(".md") and "/mdtest/" in f"/{rel.lower()}":
                mdtest_files.append(rel)

    rs_file_set = set(rs_files)

    # Step 1: Lex every Rust file (zero 256 KB truncation!).
    rust_analyses: dict[str, RustFileAnalysis] = {}
    for rel in rs_files:
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rust_analyses[rel] = analyze_rust_source(text, path=rel)

    # Step 2: Resolve external `#[cfg(test)] mod <name>;` targets so they are classified as `test`
    # AND linked back to their parent production file!
    external_test_mod_targets: dict[str, list[str]] = defaultdict(list)  # test_file -> parent_prod_files
    parent_to_ext_test_mods: dict[str, list[str]] = defaultdict(list)
    mod_edges: dict[str, dict[str, str]] = defaultdict(dict)  # file -> mod_name -> child_file

    for rel, analysis in rust_analyses.items():
        for decl in analysis.mod_declarations:
            resolved = _resolve_mod_file(rel, decl.name, decl.explicit_path, rs_file_set)
            if resolved is not None:
                mod_edges[rel][decl.name] = resolved
                if decl.is_cfg_test:
                    external_test_mod_targets[resolved].append(rel)
                    parent_to_ext_test_mods[rel].append(resolved)

    # Detect which crates use `trybuild` in their integration tests.
    crates_with_trybuild: set[str] = set()
    for rel, analysis in rust_analyses.items():
        if "trybuild" in analysis.macro_harnesses:
            owner = _match_owning_crate(rel, crates)
            if owner is not None:
                crates_with_trybuild.add(owner.name)

    # Step 3: Classify every `.rs` and `.slt` file (strict denominator hygiene!).
    file_roles: dict[str, tuple[FileRole, str]] = {}
    file_crates: dict[str, str | None] = {}

    for slt in slt_files:
        owner = _match_owning_crate(slt, crates)
        file_crates[slt] = owner.name if owner else None
        file_roles[slt] = ("slt_harness", "sqllogictest_suite")

    for rel in rs_files:
        owner = _match_owning_crate(rel, crates)
        file_crates[rel] = owner.name if owner else None
        file_analysis = rust_analyses.get(rel)
        parts = rel.split("/")
        lower_parts = [p.lower() for p in parts]
        crate_rel = (
            rel[len(owner.root_dir) + 1 :]
            if owner and owner.root_dir and rel.startswith(owner.root_dir + "/")
            else rel
        )
        crate_parts = [p.lower() for p in crate_rel.split("/")]
        fname = parts[-1]

        # 3a. Benchmarks (benches/, benchmarks/, [[bench]], Criterion macros) — NEVER tests/prod!
        if (
            rel in bench_target_paths
            or "benches" in lower_parts[:-1]
            or "benchmarks" in lower_parts[:-1]
            or (
                file_analysis is not None
                and "criterion" in file_analysis.macro_harnesses
                and "src" not in crate_parts[:1]
            )
        ):
            file_roles[rel] = ("benchmark", "cargo_benchmark")
            continue

        # 3b. Examples (examples/, [[example]])
        if rel in example_target_paths or "examples" in crate_parts[:2] or "examples" in lower_parts[:1]:
            file_roles[rel] = ("example", "cargo_example")
            continue

        # 3c. Build scripts
        if fname == "build.rs" and (len(crate_parts) == 1 or len(parts) == 1):
            file_roles[rel] = ("build_script", "cargo_build_script")
            continue

        # 3d. Fixture/corpus/truth trees (e.g. ruff's resources/{corpus,valid}/ & truth/)
        is_fix, fix_reason = _is_fixture_or_corpus_path(rel)
        if is_fix:
            file_roles[rel] = ("fixture_or_corpus", fix_reason)
            continue

        # 3e. `trybuild` UI compile-fail/compile-pass snippets (e.g. axum 121, clap 36, anyhow)
        stem_no_ext = rel[:-3]
        in_tests_dir = "tests" in crate_parts[:-1] or "tests" in lower_parts[:-1]
        has_trybuild_dir = any(d in _TRYBUILD_DIR_NAMES for d in lower_parts[:-1])
        if in_tests_dir and (
            has_trybuild_dir
            or stem_no_ext in stderr_stems
            or (
                owner is not None
                and owner.name in crates_with_trybuild
                and any(d in ("ui", "fail", "pass", "cases") for d in lower_parts[:-1])
            )
        ):
            file_roles[rel] = ("trybuild_ui", "trybuild_ui_snippet")
            continue
        if has_trybuild_dir and stem_no_ext in stderr_stems:
            file_roles[rel] = ("trybuild_ui", "trybuild_ui_snippet")
            continue

        # 3f. External `#[cfg(test)] mod tests;` targets
        if rel in external_test_mod_targets:
            file_roles[rel] = ("test", "external_cfg_test_mod")
            continue

        # 3g. Cargo integration tests (`tests/`, `[[test]]`)
        if rel in test_target_paths or in_tests_dir:
            file_roles[rel] = ("test", "cargo_integration_test")
            continue

        # 3h. Everything else inside crate source tree is production Rust code.
        file_roles[rel] = ("production", "rust_source")

    # Step 4: Build crate module tree & `pub use` re-export map for grouped `use` resolution.
    # crate_lib_name -> module_path (e.g. "de" or "de::value") -> file_path
    crate_module_map: dict[str, dict[str, str]] = defaultdict(dict)
    # crate_lib_name -> exported_symbol (from `pub use` in lib.rs/submods) -> set of target files
    crate_reexport_map: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    # crate_name -> list of all production files in that crate
    crate_prod_files: dict[str, list[str]] = defaultdict(list)
    crate_by_lib_name: dict[str, CargoCrate] = {}
    crate_by_name: dict[str, CargoCrate] = {}

    for c in crates:
        crate_by_lib_name[c.lib_name] = c
        crate_by_name[c.name] = c

    for rel, (role, _) in file_roles.items():
        if role == "production":
            c_name = file_crates.get(rel)
            if c_name:
                crate_prod_files[c_name].append(rel)

    # Walk each crate's `mod` tree starting from `lib.rs` (and any bin roots).
    def _index_mod_tree(
        crate: CargoCrate,
        file_path: str,
        mod_prefix: tuple[str, ...],
        visited: set[str],
    ) -> None:
        if file_path in visited:
            return
        visited.add(file_path)
        if mod_prefix:
            crate_module_map[crate.lib_name]["::".join(mod_prefix)] = file_path
        else:
            crate_module_map[crate.lib_name][""] = file_path

        for child_name, child_file in mod_edges.get(file_path, {}).items():
            if file_roles.get(child_file, ("production", ""))[0] != "production":
                continue
            _index_mod_tree(crate, child_file, (*mod_prefix, child_name), visited)

    for c in crates:
        visited_mods: set[str] = set()
        if c.lib_path and c.lib_path in rust_analyses:
            _index_mod_tree(c, c.lib_path, (), visited_mods)
        # Also map `src/<subpath>.rs` directly for crates using macro-generated `mod` trees
        for prod_f in crate_prod_files.get(c.name, ()):
            if prod_f in visited_mods:
                continue
            crate_rel = (
                prod_f[len(c.root_dir) + 1 :]
                if c.root_dir and prod_f.startswith(c.root_dir + "/")
                else prod_f
            )
            if crate_rel.startswith("src/"):
                sub = crate_rel[4:]
                if sub.endswith("/mod.rs"):
                    mod_key = sub[:-7].replace("/", "::")
                elif sub.endswith(".rs") and sub not in ("lib.rs", "main.rs"):
                    mod_key = sub[:-3].replace("/", "::")
                else:
                    mod_key = ""
                if mod_key and mod_key not in crate_module_map[c.lib_name]:
                    crate_module_map[c.lib_name][mod_key] = prod_f

    # Index `pub use` re-exports from every crate's `lib.rs` and submodules.
    for c in crates:
        mod_map = crate_module_map.get(c.lib_name, {})
        for prod_f in crate_prod_files.get(c.name, ()):
            prod_analysis = rust_analyses.get(prod_f)
            if prod_analysis is None:
                continue
            is_lib_root = prod_f == c.lib_path
            for u in prod_analysis.uses:
                if not u.is_pub:
                    continue
                path_parts = [p for p in u.path.split("::") if p]
                if not path_parts:
                    continue
                # Normalize `crate::...` or `self::...` relative to crate root.
                if path_parts[0] in ("crate", "self") or path_parts[0] == c.lib_name:
                    rel_parts = path_parts[1:]
                else:
                    rel_parts = path_parts

                # Find longest matching module prefix in `mod_map`
                target_file: str | None = None
                for k in range(len(rel_parts), 0, -1):
                    cand_key = "::".join(rel_parts[:k])
                    if cand_key in mod_map:
                        target_file = mod_map[cand_key]
                        break
                if target_file is None:
                    continue

                if is_lib_root:
                    if u.is_glob:
                        # `pub use crate::de::*;` exposes everything in `de` on the facade
                        crate_reexport_map[c.lib_name]["*"].add(target_file)
                    else:
                        exported_sym = u.alias or (rel_parts[-1] if rel_parts else "")
                        if exported_sym:
                            crate_reexport_map[c.lib_name][exported_sym].add(target_file)
                else:
                    # Submodule re-export also links through crate facade
                    exported_sym = u.alias or (rel_parts[-1] if rel_parts else "")
                    if exported_sym:
                        crate_reexport_map[c.lib_name][exported_sym].add(target_file)

    # Step 5: Resolve test files' `use` statements -> production files (`direct_import` & `crate_facade`).
    direct_import_tests: dict[str, set[str]] = defaultdict(set)
    crate_facade_tests: dict[str, set[str]] = defaultdict(set)
    # Track harness paradigms per crate (insta, mdtest, slt, rgtest, test_case, trybuild)
    crate_harnesses: dict[str, set[str]] = defaultdict(set)
    repo_has_slt = bool(slt_files)

    for snap in snap_files:
        owner = _match_owning_crate(snap, crates)
        if owner:
            crate_harnesses[owner.name].add("insta")
    for mdt in mdtest_files:
        owner = _match_owning_crate(mdt, crates)
        if owner:
            crate_harnesses[owner.name].add("mdtest")
    for slt in slt_files:
        owner = _match_owning_crate(slt, crates)
        if owner:
            crate_harnesses[owner.name].add("slt")
    for c_name in crates_with_trybuild:
        crate_harnesses[c_name].add("trybuild")

    for rel, analysis in rust_analyses.items():
        owner = _match_owning_crate(rel, crates)
        if owner:
            for h in analysis.macro_harnesses:
                if h != "criterion":
                    crate_harnesses[owner.name].add(h)

        role, _ = file_roles.get(rel, ("production", ""))
        if role not in ("test", "trybuild_ui"):
            continue

        # Resolve every `use` statement in this integration test file!
        for u in analysis.uses:
            parts = [p for p in u.path.split("::") if p]
            if not parts:
                continue
            head = parts[0]
            if head in ("std", "core", "alloc", "super", "self"):
                continue

            target_crate = crate_by_lib_name.get(head)
            if target_crate is None and head == "crate" and owner is not None:
                target_crate = owner
            if target_crate is None:
                continue

            mod_map = crate_module_map.get(target_crate.lib_name, {})
            reexp_map = crate_reexport_map.get(target_crate.lib_name, {})
            tail = parts[1:]

            # Link crate lib.rs directly when crate is imported
            if target_crate.lib_path:
                direct_import_tests[target_crate.lib_path].add(rel)

            matched_specific = False
            # Try exact module path match (e.g. `serde_json::de::Deserializer` -> `src/de.rs`)
            for k in range(len(tail), 0, -1):
                mod_key = "::".join(tail[:k])
                if mod_key in mod_map:
                    direct_import_tests[mod_map[mod_key]].add(rel)
                    matched_specific = True
                    break

            # Try `pub use` re-export symbol lookup (e.g. `serde_json::from_str` -> `src/de.rs`)
            if tail:
                sym = tail[0]
                if sym in reexp_map:
                    for target_f in reexp_map[sym]:
                        direct_import_tests[target_f].add(rel)
                    matched_specific = True
                elif sym == "*" and "*" in reexp_map:
                    for target_f in reexp_map["*"]:
                        direct_import_tests[target_f].add(rel)
                    matched_specific = True

            # Regardless, integration tests exercising a crate via its public facade
            # reach all production modules of that crate through the crate facade.
            if not matched_specific or tail:
                for prod_f in crate_prod_files.get(target_crate.name, ()):
                    crate_facade_tests[prod_f].add(rel)

        # Even if a test invokes crate items via fully-qualified paths without `use`
        # (e.g. `anyhow::anyhow!(...)`, `rgtest!(...)`), tests inside a crate's `tests/`
        # exercise that owning crate's public facade!
        if owner is not None and role == "test":
            for prod_f in crate_prod_files.get(owner.name, ()):
                crate_facade_tests[prod_f].add(rel)

    # Workspace-level SLT harness (e.g. DataFusion's top-level `datafusion/sqllogictest/`
    # tests ALL core datafusion workspace crates!).
    if repo_has_slt:
        for c in crates:
            if "slt" not in crate_harnesses[c.name] and (
                c.name.startswith("datafusion") or any("sqllogictest" in s for s in slt_files)
            ):
                crate_harnesses[c.name].add("slt")

    # Step 6: Assign categorical reachability for every production file (NO fake percentages!).
    reachability: dict[str, ReachabilityEvidence] = {}
    for rel, (role, _) in file_roles.items():
        if role != "production":
            continue
        reach_analysis = rust_analyses.get(rel)
        c_name = file_crates.get(rel)

        signals: list[ReachabilityKind] = []
        linked_tests: set[str] = set()
        inline_count = 0
        doctest_count = 0

        if reach_analysis is not None:
            ext_mods = parent_to_ext_test_mods.get(rel, [])
            if reach_analysis.has_inline_tests or ext_mods:
                signals.append("inline_cfg_test")
                inline_count = max(
                    reach_analysis.test_attr_count,
                    len(reach_analysis.inline_test_blocks),
                    len(ext_mods),
                )
                linked_tests.update(ext_mods)
            if reach_analysis.runnable_doctest_count > 0:
                signals.append("doctest")
                doctest_count = reach_analysis.runnable_doctest_count

        if rel in direct_import_tests:
            signals.append("direct_import")
            linked_tests.update(direct_import_tests[rel])

        if rel in crate_facade_tests:
            signals.append("crate_facade")
            linked_tests.update(crate_facade_tests[rel])

        harnesses = tuple(sorted(crate_harnesses.get(c_name, set()))) if c_name else ()
        if harnesses:
            signals.append("fixture_or_slt_harness")

        primary: ReachabilityKind = signals[0] if signals else "unreached"
        reason_parts: list[str] = []
        if "inline_cfg_test" in signals:
            reason_parts.append(f"inline_tests={inline_count}")
        if "doctest" in signals:
            reason_parts.append(f"doctests={doctest_count}")
        if "direct_import" in signals:
            reason_parts.append(f"direct_imports={len(direct_import_tests[rel])}")
        if "crate_facade" in signals:
            reason_parts.append(f"crate_facade_tests={len(crate_facade_tests[rel])}")
        if harnesses:
            reason_parts.append("harnesses=" + ",".join(harnesses))

        reachability[rel] = ReachabilityEvidence(
            primary=primary,
            signals=tuple(signals),
            linked_tests=tuple(sorted(linked_tests)),
            doctest_count=doctest_count,
            inline_test_count=inline_count,
            harness_kinds=harnesses,
            reason="; ".join(reason_parts) if reason_parts else "no_static_test_signal",
        )

    # Step 7: Build ParadigmInventory for corpus observability & parity assertions.
    inline_cfg_files = 0
    cfg_compound_files = 0
    ext_mod_files = 0
    doctest_files = 0
    runnable_doctests = 0
    rgtest_files = 0
    test_case_files = 0

    for rel, analysis in rust_analyses.items():
        role, _ = file_roles.get(rel, ("production", ""))
        if role == "production":
            if any(b.kind in ("cfg_test", "cfg_compound_test", "external_mod_test") for b in analysis.inline_test_blocks):
                inline_cfg_files += 1
            if any(b.kind == "cfg_compound_test" for b in analysis.inline_test_blocks):
                cfg_compound_files += 1
            if analysis.external_test_mods:
                ext_mod_files += 1
        if analysis.runnable_doctest_count > 0:
            doctest_files += 1
            runnable_doctests += analysis.runnable_doctest_count
        if "rgtest" in analysis.macro_harnesses:
            rgtest_files += 1
        if "test_case" in analysis.macro_harnesses:
            test_case_files += 1

    paradigms = ParadigmInventory(
        inline_cfg_test_files=inline_cfg_files,
        cfg_compound_test_files=cfg_compound_files,
        external_test_mod_files=ext_mod_files,
        doctest_files=doctest_files,
        runnable_doctests=runnable_doctests,
        trybuild_ui_files=sum(1 for r, _ in file_roles.values() if r == "trybuild_ui"),
        benchmark_files=sum(1 for r, _ in file_roles.values() if r == "benchmark"),
        example_files=sum(1 for r, _ in file_roles.values() if r == "example"),
        fixture_or_corpus_files=sum(1 for r, _ in file_roles.values() if r == "fixture_or_corpus"),
        slt_files=len(slt_files),
        insta_snapshot_files=len(snap_files),
        mdtest_files=len(mdtest_files),
        rgtest_files=rgtest_files,
        test_case_files=test_case_files,
    )

    return RepoStaticAnalysis(
        workspace=workspace,
        file_roles=file_roles,
        file_crates=file_crates,
        rust_analyses=rust_analyses,
        reachability=reachability,
        paradigms=paradigms,
        all_repo_files=all_repo_files,
    )
