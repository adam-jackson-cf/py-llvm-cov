"""Entity- and DTD-safe stdlib XML parsing helpers for Cobertura coverage reports."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import NoReturn
from xml.parsers import expat

_ENTITY_RE = re.compile(r"<!\s*ENTITY\b", re.IGNORECASE)
_DOCTYPE_RE = re.compile(r"<!\s*DOCTYPE\b[^>]*>", re.IGNORECASE | re.DOTALL)
_REMAINING_DOCTYPE_RE = re.compile(r"<!\s*DOCTYPE\b", re.IGNORECASE)
# Canonical Cobertura DTD emitted verbatim by `cargo llvm-cov report --cobertura` and Cobertura tools:
#   <!DOCTYPE coverage SYSTEM "https://cobertura.sourceforge.net/xml/coverage-04.dtd">
_SAFE_COBERTURA_DOCTYPE_RE = re.compile(
    r"""^<!DOCTYPE\s+coverage\s+SYSTEM\s+(["'])https?://cobertura\.sourceforge\.net/xml/coverage-0[34]\.dtd\1\s*>$""",
    re.IGNORECASE,
)


def _reject_xml(label: str) -> NoReturn:
    raise ValueError(f"Refusing to parse XML with forbidden {label} declaration")


def _parse_with_strict_expat(cleaned_xml: str) -> ET.Element:
    """Parse XML through expat with all DTD/entity callbacks hard-disabled."""
    builder = ET.TreeBuilder()
    parser = expat.ParserCreate()
    parser.buffer_text = True
    parser.StartDoctypeDeclHandler = lambda *_args: _reject_xml("DOCTYPE")
    parser.EntityDeclHandler = lambda *_args: _reject_xml("ENTITY")
    parser.UnparsedEntityDeclHandler = lambda *_args: _reject_xml("ENTITY")
    parser.ExternalEntityRefHandler = lambda *_args: _reject_xml("external entity")
    parser.StartElementHandler = builder.start
    parser.EndElementHandler = builder.end
    parser.CharacterDataHandler = builder.data

    try:
        parser.Parse(cleaned_xml, True)
    except expat.ExpatError as exc:
        raise ValueError(f"Malformed XML: {exc}") from exc
    return builder.close()


def parse_xml_safe(content: str | bytes, *, allow_cobertura_dtd: bool = False) -> ET.Element:
    """Parse XML while strictly rejecting ``<!ENTITY`` and unsafe ``<!DOCTYPE`` declarations.

    Standard ``cargo llvm-cov report --cobertura`` exports include a benign header:
    ``<!DOCTYPE coverage SYSTEM "https://cobertura.sourceforge.net/xml/coverage-04.dtd">``.
    When ``allow_cobertura_dtd=True``, at most one matching canonical Cobertura DTD declaration
    (with no internal DTD subset) is stripped before parsing so the XML parser never processes
    any DTD. All ``<!ENTITY`` declarations, internal subsets (``[...]``), ``PUBLIC`` DTDs,
    arbitrary ``SYSTEM`` URIs, multiple ``<!DOCTYPE`` declarations, and malformed/unclosed
    declarations raise ``ValueError``.
    """
    text = content.decode("utf-8-sig") if isinstance(content, bytes) else content.lstrip("\ufeff")

    if _ENTITY_RE.search(text):
        _reject_xml("ENTITY")

    doctype_count = 0

    def _validate_doctype(match: re.Match[str]) -> str:
        nonlocal doctype_count
        doctype_count += 1
        if doctype_count > 1:
            raise ValueError("Refusing to parse XML with multiple DOCTYPE declarations")
        decl = match.group(0)
        if "[" in decl:
            raise ValueError("Refusing to parse XML with internal DTD subset")
        if allow_cobertura_dtd and _SAFE_COBERTURA_DOCTYPE_RE.match(decl.strip()):
            return ""
        _reject_xml("DOCTYPE")

    cleaned = _DOCTYPE_RE.sub(_validate_doctype, text)
    if _REMAINING_DOCTYPE_RE.search(cleaned):
        _reject_xml("DOCTYPE")

    return _parse_with_strict_expat(cleaned)
