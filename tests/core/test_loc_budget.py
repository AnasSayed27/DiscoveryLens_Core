"""Slice 6b runtime LOC budget gate verifying core/*.py stays in [1100, 1300]."""

from __future__ import annotations

from pathlib import Path


def test_core_runtime_loc_within_budget() -> None:
    """Vault Gear: verify total runtime LOC across core/*.py fits [1100, 1300]."""
    core_dir = Path(__file__).resolve().parents[2] / "core"
    files = sorted(core_dir.glob("*.py"))
    assert files, "Expected core/*.py files"
    total_loc = sum(len(path.read_text(encoding="utf-8").splitlines()) for path in files)
    assert 1100 <= total_loc <= 1300, f"core/*.py LOC {total_loc} outside [1100, 1300]"
