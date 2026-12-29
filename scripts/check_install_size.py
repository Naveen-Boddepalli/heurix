"""Install Heurix without extras into a fresh environment and fail if it grew too large.

Usage: python scripts/check_install_size.py [--max-mb N]
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_MB = 10.0
# MarkupSafe's compiled speedups are optional, and it falls back to pure Python.
NATIVE_ALLOWED = {"markupsafe"}


def measure(site: Path) -> tuple[dict[str, int], list[str]]:
    """Return bytes per top-level entry and the compiled modules outside the allowed packages."""
    sizes: dict[str, int] = {}
    native: list[str] = []
    for file in site.rglob("*"):
        if not file.is_file():
            continue
        relative = file.relative_to(site)
        sizes[relative.parts[0]] = sizes.get(relative.parts[0], 0) + file.stat().st_size
        if file.suffix in {".so", ".pyd", ".dylib"} and relative.parts[0] not in NATIVE_ALLOWED:
            native.append(relative.as_posix())
    return sizes, sorted(native)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-mb", type=float, default=MAX_MB)
    limit = parser.parse_args().max_mb

    with tempfile.TemporaryDirectory() as tmp:
        env = Path(tmp) / "env"
        venv.create(env, with_pip=False)
        python = env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        # --no-compile keeps the measurement independent of the Python version's bytecode.
        pip = [sys.executable, "-m", "pip", "--python", str(python), "install", "--quiet", "--no-compile"]
        subprocess.run([*pip, str(ROOT)], check=True)
        site = subprocess.run(
            [str(python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        sizes, native = measure(Path(site))

    total = sum(sizes.values()) / 1e6
    for name, size in sorted(sizes.items(), key=lambda item: -item[1])[:10]:
        print(f"{size / 1e6:6.2f} MB  {name}")
    print(f"{total:6.2f} MB  total (limit {limit:g} MB)")
    if native:
        print("Unexpected compiled modules: " + ", ".join(native), file=sys.stderr)
    if total > limit:
        print(f"The default install is over the {limit:g} MB limit.", file=sys.stderr)
    return 1 if native or total > limit else 0


if __name__ == "__main__":
    raise SystemExit(main())
