"""Sandbox entrypoint for Nusantara Forex Desk (predicted-forex-week-01).

The make.fun sandbox is offline and secret-free: this program only copies the
bind receipt PREDICTED.json from the repository root to /output. The live
forex bot is bot.py and runs on the entrant's own machine.
"""

import os
import shutil
import sys
from pathlib import Path


def main() -> int:
    source_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(source_dir / "PREDICTED.json", output_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"cannot copy PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
