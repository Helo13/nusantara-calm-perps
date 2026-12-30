"""Sandbox entrypoint for predicted-perps-week-01.

Copies PREDICTED.json from beside this script to $MAKEFUN_OUTPUT_DIR/PREDICTED.json
(defaulting to /output/PREDICTED.json), byte-identical with mode 0644, and exits.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


def main() -> int:
    """Copy PREDICTED.json beside main.py to the configured output directory."""
    script_path = Path(__file__).resolve()
    src = script_path.parent / "PREDICTED.json"
    if not src.is_file():
        print(
            f"Error: required receipt file not found at {src} "
            f"(expected beside {script_path.name}). "
            "Run bind.py first to generate PREDICTED.json.",
            file=sys.stderr,
        )
        return 1

    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    output_dir.mkdir(parents=True, exist_ok=True)
    dst = output_dir / "PREDICTED.json"

    with src.open("rb") as src_fh, dst.open("wb") as dst_fh:
        shutil.copyfileobj(src_fh, dst_fh)
        dst_fh.flush()
        os.fsync(dst_fh.fileno())
    os.chmod(dst, 0o644)

    src_size = src.stat().st_size
    dst_size = dst.stat().st_size
    if src_size != dst_size:
        dst.unlink(missing_ok=True)
        print(
            f"Error: copied file size mismatch for {dst}: "
            f"source={src_size} bytes, destination={dst_size} bytes",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
