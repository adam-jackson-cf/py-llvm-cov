"""Path normalization, CI/Docker remapping, and Cargo registry/stdlib filtering."""

from __future__ import annotations

import os
import posixpath
from pathlib import Path

# External / non-project path markers from Rust toolchains and Cargo registries.
_EXTERNAL_PATH_MARKERS: tuple[str, ...] = (
    "/.cargo/registry/",
    "/cargo/registry/",
    "/.cargo/git/",
    "/cargo/git/",
    "/.rustup/toolchains/",
    "/rustc/",
    "/library/std/src/",
    "/library/core/src/",
    "/library/alloc/src/",
    "/library/proc_macro/src/",
    "/library/test/src/",
)

# Common CI/Docker workspace prefixes stripped when remapping absolute report paths.
_CI_WORKSPACE_PREFIXES: tuple[str, ...] = (
    "/github/workspace/",
    "/__w/",
    "/workspace/",
    "/work/",
    "/src/",
    "/builds/",
    "/runner/_work/",
    "/home/runner/work/",
)


def _strip_dot_slash_prefix(path: str) -> str:
    """Strip only repeated ``./`` path prefixes without corrupting dotfiles or ``../``."""
    while path.startswith("./"):
        path = path[2:]
    return path


def _has_parent_traversal(path: str) -> bool:
    """Return True if *path* is ``..`` or starts with ``../``."""
    return path == ".." or path.startswith("../")


def to_posix_path(raw: str) -> str:
    """Normalize path separators to POSIX forward slashes without touching leading slash."""
    cleaned = raw.strip().replace("\\", "/")
    if cleaned.startswith("file://"):
        cleaned = cleaned[7:]
    if not cleaned:
        return ""
    # Handle Windows drive prefixes like C:/foo, C://foo, or C:
    if len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":":
        drive = cleaned[:2]
        tail = cleaned[2:]
        if not tail:
            return f"{drive}/"
        if tail.startswith("/"):
            # Collapse multiple leading slashes so posixpath.normpath never preserves `//`.
            rest = posixpath.normpath("/" + tail.lstrip("/"))
            return f"{drive}{rest}"
        rest = posixpath.normpath(tail)
        return f"{drive}/{rest}"
    # Collapse leading double slash (`//foo`) so posixpath.normpath yields `/foo`.
    if cleaned.startswith("//"):
        cleaned = "/" + cleaned.lstrip("/")
    return posixpath.normpath(cleaned)


def is_external_rust_path(path: str) -> bool:
    """Return True if *path* belongs to Cargo registry, rustup, rustc, or Rust stdlib."""
    norm = to_posix_path(path)
    lower = norm.lower()
    if lower.startswith(("~/.cargo/", ".cargo/")):
        return True
    for marker in _EXTERNAL_PATH_MARKERS:
        if marker in lower:
            return True
    # Windows equivalents after slash normalization: e.g. C:/Users/x/.cargo/registry/...
    return "/.cargo/registry/src/" in lower or "/.cargo/git/checkouts/" in lower


def _strip_ci_prefix(norm: str) -> list[str]:
    """Generate candidate relative paths by stripping known CI/Docker workspace prefixes."""
    candidates: list[str] = []
    lower = norm.lower()
    for prefix in _CI_WORKSPACE_PREFIXES:
        idx = lower.find(prefix)
        if idx == 0:
            tail = norm[len(prefix) :].lstrip("/")
            if tail:
                candidates.append(tail)
                # GitHub Actions /__w/<repo>/<repo>/... and /home/runner/work/<repo>/<repo>/...
                parts = tail.split("/")
                if len(parts) > 2:
                    candidates.append("/".join(parts[2:]))
                if len(parts) > 1:
                    candidates.append("/".join(parts[1:]))
    return candidates


def normalize_coverage_path(
    raw_path: str,
    *,
    repo_root: Path | None = None,
    known_repo_files: set[str] | None = None,
) -> str:
    """Normalize a path from a coverage artifact to a canonical repo-relative POSIX path.

    Handles:
    - Exact containment within *repo_root* (including macOS ``/private/var`` vs ``/var`` symlinks).
    - CI/Docker absolute paths (``/github/workspace/...``, ``/__w/repo/repo/...``,
      ``/home/runner/work/repo/repo/...``).
    - Tail-matching against *known_repo_files* (or filesystem checks under *repo_root*)
      when coverage was generated on another machine/container.
    - Preserves dotfiles/dotdirs (``.hidden/lib.rs``) and never strips ``../`` traversal
      segments into fake repo-relative paths.
    """
    norm = to_posix_path(raw_path)
    if not norm:
        return ""

    if repo_root is None:
        return _strip_dot_slash_prefix(norm)

    resolved_root = repo_root.resolve()
    root_posix = to_posix_path(str(resolved_root))
    raw_root_posix = to_posix_path(str(repo_root))

    # 1. Direct prefix match against repo_root (both raw and resolved).
    for prefix in (root_posix, raw_root_posix):
        pref = prefix.rstrip("/") + "/"
        if norm.startswith(pref):
            return norm[len(pref) :]
        if norm == prefix.rstrip("/"):
            return "."

    # 2. If it's already a relative path, strip only repeated `./` prefixes; never strip `../` or `.dotfile`.
    is_abs = norm.startswith("/") or (len(norm) >= 2 and norm[0].isalpha() and norm[1] == ":")
    if not is_abs:
        rel = _strip_dot_slash_prefix(norm)
        if _has_parent_traversal(rel):
            return rel
        if known_repo_files is not None and rel in known_repo_files:
            return rel
        if (resolved_root / rel).exists():
            return rel
        return rel

    # 3. Realpath containment check (handles macOS /var -> /private/var symlinks).
    if os.path.isabs(raw_path):
        try:
            candidate_real = Path(raw_path).resolve()
            if candidate_real.is_relative_to(resolved_root):
                return candidate_real.relative_to(resolved_root).as_posix()
        except OSError:
            pass

    # 4. Known CI/Docker workspace prefixes.
    for cand in _strip_ci_prefix(norm):
        if _has_parent_traversal(cand):
            continue
        if known_repo_files is not None:
            if cand in known_repo_files:
                return cand
        elif (resolved_root / cand).exists():
            return cand

    # 5. Suffix tail matching against repo_root or known_repo_files for arbitrary container paths.
    parts = [p for p in norm.split("/") if p and not p.endswith(":")]
    for i in range(1, len(parts)):
        tail = "/".join(parts[i:])
        if _has_parent_traversal(tail):
            continue
        if known_repo_files is not None:
            if tail in known_repo_files:
                return tail
        elif (resolved_root / tail).exists():
            return tail

    # 6. Fallback: strip CI prefix best-effort even when file isn't on local disk.
    ci_candidates = _strip_ci_prefix(norm)
    if ci_candidates:
        return ci_candidates[0]

    return norm
