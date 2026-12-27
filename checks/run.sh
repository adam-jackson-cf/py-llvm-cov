#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

TIER="edit"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --tier)
      TIER="${2:-edit}"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

echo "[py-llvm-cov] Running ruff lint (tier=${TIER})..."
uv run ruff check src tests

echo "[py-llvm-cov] Running mypy --strict (tier=${TIER})..."
uv run mypy --strict src/py_llvm_cov tests

echo "[py-llvm-cov] Running pytest suite (tier=${TIER})..."
if [[ "${TIER}" == "edit" ]]; then
  uv run pytest -q -m "not live_oracle and not corpus"
elif [[ "${TIER}" == "commit" || "${TIER}" == "ci" ]]; then
  uv run pytest -v
else
  echo "Unknown tier: ${TIER} (expected edit|commit|ci)" >&2
  exit 2
fi

if [[ "${TIER}" == "commit" || "${TIER}" == "ci" ]]; then
  echo "[py-llvm-cov] Building pure-Python wheel + sdist and validating PyPI metadata..."
  TMP_DIST="$(mktemp -d)"
  TMP_VENV_WHL="$(mktemp -d)"
  TMP_VENV_SDIST="$(mktemp -d)"
  trap 'rm -rf "${TMP_DIST}" "${TMP_VENV_WHL}" "${TMP_VENV_SDIST}"' EXIT

  uv build --out-dir "${TMP_DIST}"
  uv run twine check --strict "${TMP_DIST}"/*

  echo "[py-llvm-cov] Verifying wheel and sdist archive contents..."
  TMP_DIST="${TMP_DIST}" uv run python - <<'PY'
import os
import tarfile
import zipfile
from pathlib import Path

dist_dir = Path(os.environ["TMP_DIST"])
whl = next(dist_dir.glob("py_llvm_cov-*.whl"))
with zipfile.ZipFile(whl) as zf:
    names = set(zf.namelist())
    assert "py_llvm_cov/py.typed" in names, "Missing py.typed in wheel"
    assert any(n.endswith("licenses/LICENSE") for n in names), "Missing LICENSE in wheel"
    assert any(n.endswith("licenses/THIRD_PARTY_NOTICES.md") for n in names), (
        "Missing THIRD_PARTY_NOTICES.md in wheel"
    )
    assert not any("HANDOFF.md" in n for n in names), "HANDOFF.md leaked into wheel"

sdist = next(dist_dir.glob("py_llvm_cov-*.tar.gz"))
with tarfile.open(sdist, "r:gz") as tf:
    names = tf.getnames()
    assert any(n.endswith("/LICENSE") for n in names), "Missing LICENSE in sdist"
    assert any(n.endswith("/THIRD_PARTY_NOTICES.md") for n in names), (
        "Missing THIRD_PARTY_NOTICES.md in sdist"
    )
    assert any(n.endswith("/README.md") for n in names), "Missing README.md in sdist"
    assert any(n.endswith("/CHANGELOG.md") for n in names), "Missing CHANGELOG.md in sdist"
    assert not any("HANDOFF.md" in n for n in names), "HANDOFF.md leaked into sdist"
print("Archive verification passed:", whl.name, sdist.name)
PY

  WHEEL_PATH="$(ls "${TMP_DIST}"/py_llvm_cov-*.whl | head -n 1)"
  SDIST_PATH="$(ls "${TMP_DIST}"/py_llvm_cov-*.tar.gz | head -n 1)"

  echo "[py-llvm-cov] Running isolated --no-deps wheel + CLI smoke test..."
  uv venv --no-project "${TMP_VENV_WHL}" >/dev/null 2>&1
  uv pip install --python "${TMP_VENV_WHL}/bin/python" --no-deps "${WHEEL_PATH}" >/dev/null

  "${TMP_VENV_WHL}/bin/py-llvm-cov" --version
  "${TMP_VENV_WHL}/bin/python" - <<'PY'
import tempfile
from pathlib import Path
import py_llvm_cov

# Verify LLVM segment-span expansion
stats = py_llvm_cov.expand_llvm_segments([
    [1, 1, 2, True, True, False],
    [4, 2, 0, False, False, False],
    [6, 1, 0, True, True, False],
    [8, 2, 0, False, False, False],
])
assert stats.line_hits == {1: 2, 2: 2, 3: 2, 4: 2, 6: 0, 7: 0, 8: 0}, stats.line_hits
assert (stats.lines.covered, stats.lines.count) == (4, 7)

# Verify Rust lexer + workspace reachability + strict epistemic separation
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    (root / "src").mkdir()
    (root / "Cargo.toml").write_text('[package]\nname = "smoke"\nversion = "0.1.0"\n', encoding="utf-8")
    (root / "src" / "lib.rs").write_text(
        'pub fn quote() -> char { \'"\' }\n#[cfg(all(test, not(miri)))]\nmod tests { #[test] fn ok() {} }\n',
        encoding="utf-8",
    )
    rep = py_llvm_cov.analyze_repository(root)
    assert rep.mode == "static_reachability"
    assert rep.overall_coverage_pct is None
    payload = py_llvm_cov.to_enaible_json(rep)
    assert payload["tool"] == "py-llvm-cov"
    assert payload["paradigms"]["cfg_compound_test_files"] == 1

print(f"Zero-dep wheel smoke passed: py-llvm-cov v{py_llvm_cov.__version__}")
PY

  echo "[py-llvm-cov] Running isolated --no-deps sdist + CLI smoke test..."
  uv venv --no-project "${TMP_VENV_SDIST}" >/dev/null 2>&1
  uv pip install --python "${TMP_VENV_SDIST}/bin/python" --no-deps "${SDIST_PATH}" >/dev/null
  "${TMP_VENV_SDIST}/bin/py-llvm-cov" --version
fi

echo "[py-llvm-cov] All checks passed (tier=${TIER})."
