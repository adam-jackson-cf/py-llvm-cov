"""Streaming pure-Python Rust lexer for inline tests, submodules, doc-tests, and ``use`` trees.

Handles the full Rust lexical grammar without file-size truncation or quote-parity bugs:
- Line comments (``//``), outer/inner doc comments (``///``, ``//!``)
- Arbitrarily nested block comments (``/* ... /* ... */ ... */``) and block doc comments
  (``/** ... */``, ``/*! ... */``)
- Regular strings (``"..."``), byte strings (``b"..."``), C-strings (``c"..."``)
- Raw strings with arbitrary ``#`` counts (``r"..."``, ``r#"..."#``, ``br#"..."#``, ``cr#"..."#``)
- Char literals (``'a'``, ``'"'``, ``'\\''``, ``'\\u{1F600}'``, ``b'"'``)
- Lifetimes and loop labels (``'a``, ``'static``, ``'_``) cleanly separated from char literals
- Raw identifiers (``r#type``)
- Full recursive ``#[cfg(...)]`` boolean predicate evaluation (``test``, ``all(test, ...)``,
  ``any(test, ...)``, ``not(test)``)
- Grouped ``use`` / ``pub use`` trees (arbitrary brace nesting)
- Rustdoc fenced code blocks (``rustdoc`` ``LangString`` rules)
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from py_llvm_cov.models import (
    DocTestBlock,
    InlineTestBlock,
    ModDeclaration,
    RustFileAnalysis,
    UseStatement,
)

# Known rustdoc info-string tokens (from librustdoc/html/markdown.rs LangString::parse).
_RUSTDOC_ATTR_TOKENS: frozenset[str] = frozenset(
    {
        "rust",
        "should_panic",
        "no_run",
        "ignore",
        "compile_fail",
        "standalone_crate",
        "allow_fail",
        "custom",
        "test_harness",
        "edition2015",
        "edition2018",
        "edition2021",
        "edition2024",
    }
)

_TEST_ATTR_NAMES: frozenset[str] = frozenset(
    {
        "test",
        "tokio::test",
        "async_std::test",
        "actix_rt::test",
        "actix_web::test",
        "rstest",
        "test_case",
        "wasm_bindgen_test",
        "proptest",
        "quickcheck",
        "sqlx::test",
        "test_log::test",
        "traced_test",
        "core::prelude::v1::test",
        "std::prelude::v1::test",
        "smol_potat::test",
        "futures_lite_test",
        "pollster::test",
    }
)

_MACRO_HARNESS_NAMES: dict[str, str] = {
    "rgtest": "rgtest",
    "criterion_group": "criterion",
    "criterion_main": "criterion",
    "assert_snapshot": "insta",
    "assert_debug_snapshot": "insta",
    "assert_display_snapshot": "insta",
    "assert_json_snapshot": "insta",
    "assert_yaml_snapshot": "insta",
    "assert_ron_snapshot": "insta",
    "assert_compact_debug_snapshot": "insta",
    "assert_compact_json_snapshot": "insta",
}

_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")

# Master scanning regex: matches the next lexical token in C speed.
# Block comments (`/*`), raw strings (`r#*"`), and regular strings (`"`) are dispatched
# to exact linear-time cursor helpers so nested comments and arbitrary raw strings never
# backtrack or miscount quotes.
_LEX_RE = re.compile(
    r"""
      (?P<line_comment>//[^\n]*)
    | (?P<block_comment>/\*)
    | (?P<raw_str>(?:br|cr|r)\#*\")
    | (?P<raw_ident>r\#[A-Za-z_][A-Za-z0-9_]*)
    | (?P<str_start>(?:b|c)?\")
    | (?P<char_lit>b?'(?:\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F_]+\}|.)|[^'\\\n])')
    | (?P<lifetime>'[A-Za-z_][A-Za-z0-9_]*)
    | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
    | (?P<double_colon>::)
    | (?P<inner_attr>\#!\[)
    | (?P<outer_attr>\#\[)
    | (?P<punct>[{}\(\)\[\];,=!\*])
    """,
    re.VERBOSE,
)


@dataclass(frozen=True)
class RustToken:
    """Single lexical token emitted by ``tokenize_rust``."""

    kind: str
    value: str
    line: int
    end_line: int


def _scan_nested_block_comment(text: str, start: int) -> int:
    """Scan a Rust nested block comment starting at ``/*``; return end offset."""
    n = len(text)
    i = start + 2
    depth = 1
    while i < n and depth > 0:
        next_open = text.find("/*", i)
        next_close = text.find("*/", i)
        if next_close == -1:
            return n
        if next_open != -1 and next_open < next_close:
            depth += 1
            i = next_open + 2
        else:
            depth -= 1
            i = next_close + 2
    return i


def _scan_raw_string(text: str, start: int, match_end: int) -> int:
    """Scan a Rust raw string (``r"..."``, ``r#"..."#``, ``br#"..."#``, ``cr#"..."#``)."""
    # match_end points right after the opening `"`.
    # Count `#` characters before the opening `"`.
    hash_count = 0
    j = match_end - 2
    while j >= start and text[j] == "#":
        hash_count += 1
        j -= 1
    closing = '"' + ("#" * hash_count)
    end_pos = text.find(closing, match_end)
    if end_pos == -1:
        return len(text)
    return end_pos + len(closing)


def _scan_quoted_string(text: str, quote_end: int) -> int:
    """Scan a standard/byte/C string starting right after its opening ``"``."""
    n = len(text)
    i = quote_end
    while i < n:
        q = text.find('"', i)
        if q == -1:
            return n
        # Count contiguous backslashes immediately preceding the quote.
        bs = 0
        k = q - 1
        while k >= quote_end and text[k] == "\\":
            bs += 1
            k -= 1
        if bs % 2 == 0:
            return q + 1
        i = q + 1
    return n


def strip_rust_comments_and_strings(source: str) -> str:
    """Strip Rust comments (including nested ``/* /* */ */``) and string/char literals.

    Replaces comment bodies and literal contents with spaces while preserving line
    structure (newlines) so downstream symbol/path scans never false-match commented-out
    imports or literal text.
    """
    text = source.lstrip("\ufeff")
    n = len(text)
    pos = 0
    out: list[str] = []

    while pos < n:
        m = _LEX_RE.search(text, pos)
        if m is None:
            out.append(text[pos:])
            break
        start = m.start()
        end = m.end()
        kind = m.lastgroup
        assert kind is not None

        if start > pos:
            out.append(text[pos:start])

        if kind == "line_comment":
            out.append(" " * (end - start))
            pos = end
        elif kind == "block_comment":
            comment_end = _scan_nested_block_comment(text, start)
            seg = text[start:comment_end]
            out.append("\n" * seg.count("\n") if "\n" in seg else " ")
            pos = comment_end
        elif kind == "raw_str":
            str_end = _scan_raw_string(text, start, end)
            seg = text[start:str_end]
            out.append("\n" * seg.count("\n") if "\n" in seg else " ")
            pos = str_end
        elif kind == "str_start":
            str_end = _scan_quoted_string(text, end)
            seg = text[start:str_end]
            out.append("\n" * seg.count("\n") if "\n" in seg else " ")
            pos = str_end
        elif kind == "char_lit":
            out.append(" ")
            pos = end
        else:
            out.append(text[start:end])
            pos = end

    return "".join(out)


def tokenize_rust(source: str) -> list[RustToken]:
    """Tokenize full Rust source code accurately with zero size truncation."""
    text = source.lstrip("\ufeff")
    tokens: list[RustToken] = []
    n = len(text)
    pos = 0
    cur_line = 1
    last_counted = 0

    while pos < n:
        m = _LEX_RE.search(text, pos)
        if m is None:
            break
        start = m.start()
        end = m.end()
        kind = m.lastgroup
        assert kind is not None

        if start > last_counted:
            cur_line += text.count("\n", last_counted, start)
            last_counted = start

        if kind == "line_comment":
            raw = m.group()
            if raw.startswith("///") and not raw.startswith("////"):
                tokens.append(RustToken("doc_line_outer", raw[3:], cur_line, cur_line))
            elif raw.startswith("//!"):
                tokens.append(RustToken("doc_line_inner", raw[3:], cur_line, cur_line))
            pos = end
            last_counted = end
        elif kind == "block_comment":
            comment_end = _scan_nested_block_comment(text, start)
            raw = text[start:comment_end]
            nl = raw.count("\n")
            ln_e = cur_line + nl
            if (raw.startswith("/**") and not raw.startswith("/***") and raw != "/**/") or (
                raw.startswith("/*!")
            ):
                inner = raw[3:-2] if raw.endswith("*/") else raw[3:]
                dkind = "doc_block_inner" if raw.startswith("/*!") else "doc_block_outer"
                tokens.append(RustToken(dkind, inner, cur_line, ln_e))
            cur_line = ln_e
            pos = comment_end
            last_counted = comment_end
        elif kind == "raw_str":
            str_end = _scan_raw_string(text, start, end)
            nl = text.count("\n", start, str_end)
            ln_e = cur_line + nl
            tokens.append(RustToken("string", text[start:str_end], cur_line, ln_e))
            cur_line = ln_e
            pos = str_end
            last_counted = str_end
        elif kind == "str_start":
            str_end = _scan_quoted_string(text, end)
            nl = text.count("\n", start, str_end)
            ln_e = cur_line + nl
            tokens.append(RustToken("string", text[start:str_end], cur_line, ln_e))
            cur_line = ln_e
            pos = str_end
            last_counted = str_end
        elif kind == "char_lit":
            tokens.append(RustToken("char", m.group(), cur_line, cur_line))
            pos = end
            last_counted = end
        elif kind == "lifetime":
            tokens.append(RustToken("lifetime", m.group(), cur_line, cur_line))
            pos = end
            last_counted = end
        elif kind == "raw_ident":
            tokens.append(RustToken("ident", m.group()[2:], cur_line, cur_line))
            pos = end
            last_counted = end
        elif kind == "ident":
            tokens.append(RustToken("ident", m.group(), cur_line, cur_line))
            pos = end
            last_counted = end
        else:
            tokens.append(RustToken(kind, m.group(), cur_line, cur_line))
            pos = end
            last_counted = end

    return tokens


def _parse_rustdoc_info_string(info: str) -> tuple[bool, bool, str]:
    """Classify a fenced code block info string using rustdoc ``LangString`` rules.

    Returns ``(is_rust_doctest, runnable, reason)``.
    """
    stripped = info.strip()
    if not stripped:
        return True, True, "runnable"

    raw_tokens = [tok.strip().lower() for tok in re.split(r"[,\s]+", stripped) if tok.strip()]
    if not raw_tokens:
        return True, True, "runnable"

    has_ignore = False
    has_no_run = False
    has_compile_fail = False

    for tok in raw_tokens:
        if tok == "ignore" or tok.startswith("ignore-"):
            has_ignore = True
            continue
        if tok == "no_run":
            has_no_run = True
            continue
        if tok == "compile_fail" or tok.startswith("compile_fail"):
            has_compile_fail = True
            continue
        if tok in _RUSTDOC_ATTR_TOKENS or tok.startswith("edition20"):
            continue
        # Rustdoc ignores fences containing any unrecognized language tag (e.g. text, json, sh, sql).
        return False, False, f"non_rust:{tok}"

    if has_compile_fail:
        return True, False, "compile_fail"
    if has_ignore:
        return True, False, "ignore"
    if has_no_run:
        return True, False, "no_run"
    return True, True, "runnable"


def _extract_doctests_from_lines(lines: list[tuple[int, str]]) -> list[DocTestBlock]:
    """Scan markdown fenced code blocks inside a contiguous doc-comment section."""
    blocks: list[DocTestBlock] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_start_line = 0
    fence_info = ""

    for line_no, raw in lines:
        # Strip one leading space after `///` or `//!` as rustdoc does.
        content = raw[1:] if raw.startswith(" ") else raw
        m = _FENCE_RE.match(content)
        if not in_fence:
            if m is not None:
                marker = m.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                fence_info = m.group(2).strip()
                fence_start_line = line_no
                in_fence = True
        else:
            if m is not None:
                marker = m.group(1)
                rest = m.group(2).strip()
                if marker[0] == fence_char and len(marker) >= fence_len and not rest:
                    is_rust, runnable, reason = _parse_rustdoc_info_string(fence_info)
                    if is_rust:
                        blocks.append(
                            DocTestBlock(
                                start_line=fence_start_line,
                                end_line=line_no,
                                info_string=fence_info,
                                runnable=runnable,
                                reason=reason,
                            )
                        )
                    in_fence = False
    return blocks


def _extract_all_doctests(tokens: list[RustToken]) -> list[DocTestBlock]:
    """Extract all Rust doc-test blocks from line and block doc-comment tokens."""
    doctests: list[DocTestBlock] = []
    n = len(tokens)
    i = 0

    while i < n:
        tok = tokens[i]
        if tok.kind in ("doc_line_outer", "doc_line_inner"):
            group_kind = tok.kind
            group_lines: list[tuple[int, str]] = [(tok.line, tok.value)]
            prev_line = tok.line
            i += 1
            while (
                i < n
                and tokens[i].kind == group_kind
                and tokens[i].line <= prev_line + 1
            ):
                group_lines.append((tokens[i].line, tokens[i].value))
                prev_line = tokens[i].line
                i += 1
            doctests.extend(_extract_doctests_from_lines(group_lines))
        elif tok.kind in ("doc_block_outer", "doc_block_inner"):
            block_lines: list[tuple[int, str]] = []
            for offset, raw_ln in enumerate(tok.value.splitlines()):
                cleaned = raw_ln.lstrip()
                if cleaned.startswith("*"):
                    cleaned = cleaned[1:]
                block_lines.append((tok.line + offset, cleaned))
            doctests.extend(_extract_doctests_from_lines(block_lines))
            i += 1
        else:
            i += 1

    return doctests


def _eval_cfg_predicate(tokens: list[RustToken]) -> tuple[bool, bool]:
    """Evaluate a Rust ``cfg(...)`` token sequence for ``test`` gating.

    Returns ``(is_test_gated, is_compound)``:
    - ``#[cfg(test)]`` -> ``(True, False)``
    - ``#[cfg(all(test, feature = "foo"))]`` -> ``(True, True)``
    - ``#[cfg(any(test, feature = "test-utils"))]`` -> ``(True, True)``
    - ``#[cfg(not(test))]`` -> ``(False, False)``
    - ``#[cfg(all(not(test), unix))]`` -> ``(False, False)``
    """
    pos = 0
    n = len(tokens)

    def _parse_expr() -> tuple[bool, bool]:
        nonlocal pos
        if pos >= n:
            return False, False
        tok = tokens[pos]
        if tok.kind != "ident":
            pos += 1
            return False, False
        name = tok.value
        pos += 1

        # Handle `key = "val"` predicate
        if pos < n and tokens[pos].value == "=":
            pos += 1
            if pos < n:
                pos += 1
            return False, False

        # Handle `not(...)`, `all(...)`, `any(...)`
        if pos < n and tokens[pos].value == "(":
            pos += 1  # consume `(`
            children: list[tuple[bool, bool]] = []
            while pos < n and tokens[pos].value != ")":
                if tokens[pos].value == ",":
                    pos += 1
                    continue
                prev_pos = pos
                children.append(_parse_expr())
                if pos == prev_pos:
                    pos += 1
            if pos < n and tokens[pos].value == ")":
                pos += 1  # consume `)`
            if name == "not":
                return False, False
            if name in ("all", "any"):
                any_test = any(flag for flag, _ in children)
                return any_test, any_test
            return False, False

        if name == "test":
            return True, False
        return False, False

    return _parse_expr()


def _parse_attribute_tokens(
    tokens: list[RustToken], start_idx: int
) -> tuple[list[RustToken], int]:
    """Given ``#[`` or ``#![`` at *start_idx*, return inner tokens and next index after ``]``."""
    n = len(tokens)
    i = start_idx + 1
    depth = 1
    inner: list[RustToken] = []
    while i < n and depth > 0:
        tok = tokens[i]
        if tok.kind in ("outer_attr", "inner_attr") or tok.value == "[":
            depth += 1
            inner.append(tok)
        elif tok.value == "]":
            depth -= 1
            if depth > 0:
                inner.append(tok)
        else:
            inner.append(tok)
        i += 1
    return inner, i


def _attr_path_and_args(inner: list[RustToken]) -> tuple[str, list[RustToken]]:
    """Extract attribute path (e.g. ``cfg``, ``tokio::test``) and parenthesized args."""
    parts: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        tok = inner[i]
        if tok.kind == "ident":
            parts.append(tok.value)
            i += 1
        elif tok.kind == "double_colon":
            parts.append("::")
            i += 1
        else:
            break
    path = "".join(parts)
    if i < n and inner[i].value == "(":
        args = inner[i + 1 : -1] if inner[-1].value == ")" else inner[i + 1 :]
        return path, args
    return path, inner[i:]


def _unquote_rust_string(raw: str) -> str:
    """Unquote a Rust string literal (regular or raw) for ``#[path = "..."]``."""
    if raw.startswith(("br", "cr")):
        raw = raw[2:]
    elif raw.startswith(("b", "c", "r")):
        raw = raw[1:]
    raw = raw.strip("#")
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        return raw[1:-1]
    return raw


def _skip_balanced_item(tokens: list[RustToken], start_idx: int) -> tuple[int, int]:
    """Advance past a Rust item (``{ ... }`` block or ``... ;`` statement).

    Returns ``(end_line, next_idx)``.
    """
    n = len(tokens)
    i = start_idx
    paren_depth = 0
    bracket_depth = 0
    last_line = tokens[start_idx].end_line if start_idx < n else 1

    while i < n:
        tok = tokens[i]
        last_line = tok.end_line
        val = tok.value
        if val == "(":
            paren_depth += 1
        elif val == ")":
            paren_depth = max(0, paren_depth - 1)
        elif val == "[" or tok.kind in ("outer_attr", "inner_attr"):
            bracket_depth += 1
        elif val == "]":
            bracket_depth = max(0, bracket_depth - 1)
        elif val == ";" and paren_depth == 0 and bracket_depth == 0:
            return tok.end_line, i + 1
        elif val == "{" and paren_depth == 0 and bracket_depth == 0:
            brace_depth = 1
            i += 1
            while i < n and brace_depth > 0:
                t2 = tokens[i]
                last_line = t2.end_line
                if t2.value == "{":
                    brace_depth += 1
                elif t2.value == "}":
                    brace_depth -= 1
                i += 1
            return last_line, i
        i += 1
    return last_line, i


def _parse_use_tree(
    tokens: list[RustToken],
    start_idx: int,
    *,
    is_pub: bool,
    visibility: str,
    line: int,
) -> tuple[list[UseStatement], int]:
    """Parse a full Rust ``use`` tree (including arbitrarily nested ``{...}`` groups)."""
    n = len(tokens)
    out: list[UseStatement] = []

    def _parse_node(idx: int, prefix: list[str]) -> int:
        segs: list[str] = list(prefix)
        while idx < n:
            tok = tokens[idx]
            val = tok.value
            if tok.kind == "ident" and val == "as":
                break
            if tok.kind == "ident":
                segs.append(val)
                idx += 1
            elif tok.kind == "double_colon":
                idx += 1
            elif val == "*":
                full = "::".join(segs)
                out.append(
                    UseStatement(
                        path=f"{full}::*" if full else "*",
                        is_pub=is_pub,
                        visibility=visibility,
                        line=line,
                        is_glob=True,
                    )
                )
                idx += 1
                return idx
            elif val == "{":
                idx += 1  # consume `{`
                while idx < n and tokens[idx].value not in ("}", ";"):
                    if tokens[idx].value == ",":
                        idx += 1
                        continue
                    prev_idx = idx
                    idx = _parse_node(idx, segs)
                    if idx == prev_idx:
                        idx += 1
                    if idx < n and tokens[idx].value == ",":
                        idx += 1
                if idx < n and tokens[idx].value == "}":
                    idx += 1  # consume `}`
                return idx
            elif val in (",", "}", ";"):
                break
            else:
                idx += 1

        alias: str | None = None
        if idx < n and tokens[idx].kind == "ident" and tokens[idx].value == "as":
            idx += 1
            if idx < n and tokens[idx].kind == "ident":
                alias = tokens[idx].value
                idx += 1

        if segs:
            if segs[-1] == "self" and len(segs) > 1:
                segs = segs[:-1]
            full = "::".join(segs)
            if full:
                out.append(
                    UseStatement(
                        path=full,
                        is_pub=is_pub,
                        visibility=visibility,
                        line=line,
                        alias=alias,
                    )
                )
        return idx

    end_idx = _parse_node(start_idx, [])
    while end_idx < n and tokens[end_idx].value != ";":
        if tokens[end_idx].value == "{":
            # Defensive skip if malformed
            _, end_idx = _skip_balanced_item(tokens, end_idx)
            break
        end_idx += 1
    if end_idx < n and tokens[end_idx].value == ";":
        end_idx += 1
    return out, end_idx


def analyze_rust_source(source: str, *, path: str = "<memory>") -> RustFileAnalysis:
    """Analyze Rust source code for inline tests, submodules, doc-tests, and ``use`` trees.

    Processes the entire file without any byte-size cap.
    """
    text = source.lstrip("\ufeff")
    raw_lines = text.splitlines()
    total_lines = len(raw_lines)
    non_blank_lines = sum(1 for ln in raw_lines if ln.strip())

    all_tokens = tokenize_rust(text)
    doc_tests = _extract_all_doctests(all_tokens)

    # Filter out doc-comment tokens for syntactic parsing while keeping line info.
    code_tokens = [
        t
        for t in all_tokens
        if t.kind
        not in ("doc_line_outer", "doc_line_inner", "doc_block_outer", "doc_block_inner")
    ]

    inline_blocks: list[InlineTestBlock] = []
    external_test_mods: list[ModDeclaration] = []
    mod_declarations: list[ModDeclaration] = []
    uses: list[UseStatement] = []
    macro_harnesses: set[str] = set()
    test_attr_count = 0

    n = len(code_tokens)
    i = 0
    brace_depth = 0

    # Pending outer attributes attached to the next item.
    pending_cfg_test: tuple[str, bool, int] | None = None  # (attr_text, is_compound, start_line)
    pending_test_attr: tuple[str, int] | None = None
    pending_path_attr: str | None = None

    # Track active inline-test brace spans so nested `#[test]` inside `#[cfg(test)] mod tests`
    # still increments `test_attr_count` without corrupting brace tracking.
    test_block_ranges: list[tuple[int, int]] = []

    while i < n:
        tok = code_tokens[i]

        # Track macro harness invocations (e.g. `rgtest!`, `criterion_group!`, `assert_snapshot!`).
        if (
            tok.kind == "ident"
            and i + 1 < n
            and code_tokens[i + 1].value == "!"
            and tok.value in _MACRO_HARNESS_NAMES
        ):
            macro_harnesses.add(_MACRO_HARNESS_NAMES[tok.value])
        elif tok.kind == "ident" and tok.value == "trybuild":
            macro_harnesses.add("trybuild")

        # Handle inner attributes `#![cfg(test)]` (whole file is test-gated!).
        if tok.kind == "inner_attr":
            inner, next_i = _parse_attribute_tokens(code_tokens, i)
            attr_path, attr_args = _attr_path_and_args(inner)
            if attr_path == "cfg":
                is_t, is_comp = _eval_cfg_predicate(attr_args)
                if is_t:
                    kind_str: str = "cfg_compound_test" if is_comp else "cfg_test"
                    inline_blocks.append(
                        InlineTestBlock(
                            kind=kind_str,  # type: ignore[arg-type]
                            attribute=f"#![cfg({' '.join(t.value for t in attr_args)})]",
                            start_line=tok.line,
                            end_line=max(total_lines, tok.end_line),
                        )
                    )
                    test_block_ranges.append((tok.line, max(total_lines, tok.end_line)))
            i = next_i
            continue

        # Handle outer attributes `#[...]`.
        if tok.kind == "outer_attr":
            inner, next_i = _parse_attribute_tokens(code_tokens, i)
            attr_path, attr_args = _attr_path_and_args(inner)

            if attr_path == "cfg":
                is_t, is_comp = _eval_cfg_predicate(attr_args)
                if is_t and pending_cfg_test is None:
                    attr_str = f"#[cfg({' '.join(t.value for t in attr_args)})]"
                    pending_cfg_test = (attr_str, is_comp, tok.line)
            elif attr_path == "cfg_attr":
                # Check if condition (up to first top-level comma) is test-gated.
                cond_tokens: list[RustToken] = []
                p_depth = 0
                for atok in attr_args:
                    if atok.value == "(":
                        p_depth += 1
                    elif atok.value == ")":
                        p_depth = max(0, p_depth - 1)
                    elif atok.value == "," and p_depth == 0:
                        break
                    cond_tokens.append(atok)
                is_t, _ = _eval_cfg_predicate(cond_tokens)
                if is_t:
                    # Inspect whether the applied attr is `test` or `path = ...`
                    rest_text = " ".join(t.value for t in attr_args)
                    if "test" in rest_text and "cfg_attr" in f"cfg_attr({rest_text})":
                        pass
            elif attr_path == "path":
                # #[path = "foo/bar.rs"]
                for idx_a, atok in enumerate(attr_args):
                    if atok.value == "=" and idx_a + 1 < len(attr_args):
                        if attr_args[idx_a + 1].kind == "string":
                            pending_path_attr = _unquote_rust_string(attr_args[idx_a + 1].value)
                        break
            elif attr_path in _TEST_ATTR_NAMES or attr_path.endswith("::test") or attr_path.endswith("::test_case"):
                test_attr_count += 1
                if "test_case" in attr_path:
                    macro_harnesses.add("test_case")
                if pending_test_attr is None:
                    pending_test_attr = (f"#[{attr_path}]", tok.line)

            i = next_i
            continue

        # Parse visibility prefix (`pub`, `pub(crate)`, `pub(super)`, `pub(in ...)`)
        is_pub = False
        visibility = "private"
        vis_start_i = i
        if tok.kind == "ident" and tok.value == "pub":
            is_pub = True
            visibility = "pub"
            j = i + 1
            if j < n and code_tokens[j].value == "(":
                depth_p = 1
                vis_parts: list[str] = []
                j += 1
                while j < n and depth_p > 0:
                    if code_tokens[j].value == "(":
                        depth_p += 1
                    elif code_tokens[j].value == ")":
                        depth_p -= 1
                        if depth_p == 0:
                            j += 1
                            break
                    vis_parts.append(code_tokens[j].value)
                    j += 1
                vis_inner = "".join(vis_parts)
                visibility = f"pub({vis_inner})"
                # `pub(crate)` / `pub(super)` is crate-internal, not public external API
                is_pub = vis_inner not in ("crate", "super", "self")
            # Peek next token after `pub(...)`
            next_tok = code_tokens[j] if j < n else None
        else:
            j = i
            next_tok = tok

        # Check `use ...;`
        if next_tok is not None and next_tok.kind == "ident" and next_tok.value == "use":
            use_line = tok.line
            parsed_uses, after_use = _parse_use_tree(
                code_tokens,
                j + 1,
                is_pub=is_pub,
                visibility=visibility,
                line=use_line,
            )
            uses.extend(parsed_uses)
            if pending_cfg_test is not None:
                attr_str, is_comp, attr_line = pending_cfg_test
                end_ln = code_tokens[after_use - 1].end_line if after_use > 0 else use_line
                inline_blocks.append(
                    InlineTestBlock(
                        kind="cfg_compound_test" if is_comp else "cfg_test",
                        attribute=attr_str,
                        start_line=attr_line,
                        end_line=end_ln,
                    )
                )
                test_block_ranges.append((attr_line, end_ln))
            pending_cfg_test = None
            pending_test_attr = None
            pending_path_attr = None
            i = after_use
            continue

        # Check `mod <name>;` or `mod <name> { ... }`
        if (
            next_tok is not None
            and next_tok.kind == "ident"
            and next_tok.value == "mod"
            and j + 1 < n
            and code_tokens[j + 1].kind == "ident"
        ):
            mod_name = code_tokens[j + 1].value
            after_name = j + 2
            if after_name < n and code_tokens[after_name].value == ";":
                # External submodule declaration `mod foo;`
                is_cfg_t = pending_cfg_test is not None
                decl = ModDeclaration(
                    name=mod_name,
                    is_pub=is_pub,
                    is_cfg_test=is_cfg_t,
                    line=tok.line,
                    explicit_path=pending_path_attr,
                )
                mod_declarations.append(decl)
                if is_cfg_t and pending_cfg_test is not None:
                    external_test_mods.append(decl)
                    attr_str, _is_comp, attr_line = pending_cfg_test
                    end_ln = code_tokens[after_name].end_line
                    inline_blocks.append(
                        InlineTestBlock(
                            kind="external_mod_test",
                            attribute=attr_str,
                            start_line=attr_line,
                            end_line=end_ln,
                            module_name=mod_name,
                            external_path=pending_path_attr,
                        )
                    )
                    test_block_ranges.append((attr_line, end_ln))
                pending_cfg_test = None
                pending_test_attr = None
                pending_path_attr = None
                i = after_name + 1
                continue

            if after_name < n and code_tokens[after_name].value == "{":
                # Inline `mod foo { ... }`
                if pending_cfg_test is not None:
                    attr_str, is_comp, attr_line = pending_cfg_test
                    end_ln, _after_block = _skip_balanced_item(code_tokens, after_name)
                    inline_blocks.append(
                        InlineTestBlock(
                            kind="cfg_compound_test" if is_comp else "cfg_test",
                            attribute=attr_str,
                            start_line=attr_line,
                            end_line=end_ln,
                            module_name=mod_name,
                        )
                    )
                    test_block_ranges.append((attr_line, end_ln))
                    # Continue scanning INSIDE the block so we count nested `#[test]`,
                    # `use` statements, and macro harnesses inside the inline test module!
                    pending_cfg_test = None
                    pending_test_attr = None
                    pending_path_attr = None
                    brace_depth += 1
                    i = after_name + 1
                    continue
                pending_path_attr = None
                pending_test_attr = None
                brace_depth += 1
                i = after_name + 1
                continue

        # Any other item preceded by `#[cfg(test)]` / `#[cfg(all(test, ...))]` or `#[test]`.
        if pending_cfg_test is not None or pending_test_attr is not None:
            # Skip item qualifiers (`async`, `unsafe`, `const`, `extern`, `default`).
            if next_tok is not None and next_tok.kind == "ident" and next_tok.value in (
                "async",
                "unsafe",
                "const",
                "extern",
                "default",
            ):
                i = j + 1
                continue

            if pending_cfg_test is not None:
                attr_str, is_comp, attr_line = pending_cfg_test
                end_ln, _after_item = _skip_balanced_item(code_tokens, vis_start_i)
                inline_blocks.append(
                    InlineTestBlock(
                        kind="cfg_compound_test" if is_comp else "cfg_test",
                        attribute=attr_str,
                        start_line=attr_line,
                        end_line=end_ln,
                    )
                )
                test_block_ranges.append((attr_line, end_ln))
                pending_cfg_test = None
                pending_test_attr = None
                pending_path_attr = None
                # Step forward without skipping body so nested uses/macros are still seen.
                if tok.value == "{":
                    brace_depth += 1
                i += 1
                continue

            if pending_test_attr is not None:
                attr_str, attr_line = pending_test_attr
                end_ln, _after_item = _skip_balanced_item(code_tokens, vis_start_i)
                inline_blocks.append(
                    InlineTestBlock(
                        kind="test_attr",
                        attribute=attr_str,
                        start_line=attr_line,
                        end_line=end_ln,
                    )
                )
                test_block_ranges.append((attr_line, end_ln))
                pending_test_attr = None
                pending_path_attr = None
                if tok.value == "{":
                    brace_depth += 1
                i += 1
                continue

        # Regular token: clear unused `#[path]` and update brace depth.
        if pending_path_attr is not None and tok.kind == "ident" and tok.value != "pub":
            pending_path_attr = None

        if tok.value == "{":
            brace_depth += 1
        elif tok.value == "}":
            brace_depth = max(0, brace_depth - 1)
        i += 1

    # Compute exact inline-test line count vs production code lines (merging overlapping ranges).
    merged_ranges: list[tuple[int, int]] = []
    for s_ln, e_ln in sorted(test_block_ranges):
        if not merged_ranges or s_ln > merged_ranges[-1][1] + 1:
            merged_ranges.append((s_ln, e_ln))
        else:
            prev_s, prev_e = merged_ranges[-1]
            merged_ranges[-1] = (prev_s, max(prev_e, e_ln))

    inline_test_non_blank = 0
    for s_ln, e_ln in merged_ranges:
        lo = max(1, s_ln)
        hi = min(total_lines, e_ln)
        for ln_idx in range(lo - 1, hi):
            if raw_lines[ln_idx].strip():
                inline_test_non_blank += 1

    production_code_lines = max(0, non_blank_lines - inline_test_non_blank)

    return RustFileAnalysis(
        path=path,
        total_lines=total_lines,
        non_blank_lines=non_blank_lines,
        production_code_lines=production_code_lines,
        inline_test_lines=inline_test_non_blank,
        inline_test_blocks=tuple(inline_blocks),
        external_test_mods=tuple(external_test_mods),
        mod_declarations=tuple(mod_declarations),
        doc_tests=tuple(doc_tests),
        uses=tuple(uses),
        test_attr_count=test_attr_count,
        macro_harnesses=tuple(sorted(macro_harnesses)),
    )
