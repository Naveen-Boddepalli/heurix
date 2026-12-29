"""The install-size check must count every file and flag new compiled dependencies."""

from __future__ import annotations

import runpy
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/check_install_size.py"


def test_measure_counts_files_and_flags_native_modules(tmp_path: Path) -> None:
    for name, size in {"pkg/a.py": 10, "pkg/sub/b.py": 5, "markupsafe/_speedups.so": 7, "fast/_core.so": 3}.items():
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"x" * size)
    sizes, native = runpy.run_path(str(SCRIPT))["measure"](tmp_path)
    assert sizes == {"pkg": 15, "markupsafe": 7, "fast": 3}
    assert native == ["fast/_core.so"]
