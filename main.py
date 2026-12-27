"""Sandbox entrypoint: copy the bind receipt to /output, byte for byte.

The live options bot (bot.py) runs on the entrant's own machine against
predicted.gg; this sandbox is network-isolated and only hands the grader
the PREDICTED.json bind file. Standard library only.
"""

import os
import shutil
import sys
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent
    source = Path(os.environ.get("MAKEFUN_BOT_DIR", str(here))) / "PREDICTED.json"
    if not source.exists():
        source = Path("/bot/PREDICTED.json")
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(source, output_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"cannot copy {source}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
