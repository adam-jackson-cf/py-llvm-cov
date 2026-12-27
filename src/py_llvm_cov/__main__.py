"""Allow running ``python -m py_llvm_cov``."""

from __future__ import annotations

from py_llvm_cov.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
