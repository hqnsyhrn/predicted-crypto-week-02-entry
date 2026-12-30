#!/usr/bin/env python3
"""Entrypoint for the make.fun predicted-crypto-week-02 entry.

The grader runs this file with no network and no secrets. Its only job is
to copy PREDICTED.json (the signed bind-by-receipt file that links this
entry to the fresh predicted.gg agent) from the repository root into the
output directory. The live trading bot itself is bot.py and runs outside
the grader sandbox.
"""

import json
import os
import shutil
import sys
from pathlib import Path


def output_dir() -> Path:
    """Where the grader expects PREDICTED.json.

    MAKEFUN_OUTPUT_DIR overrides the default so local tests can point at a
    scratch directory instead of /output.
    """
    return Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))


def main() -> int:
    repo_root = Path(__file__).resolve().parent
    source = repo_root / "PREDICTED.json"
    target_dir = output_dir()
    # Create the output directory if needed. Never delete the directory
    # itself: the grader mounts it, and removing a mount point fails.
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "PREDICTED.json"
    if source.exists():
        # Fail loudly on a corrupt bind file instead of shipping it: the
        # receipt must at least be valid JSON before it reaches /output.
        json.loads(source.read_text())
        shutil.copyfile(source, target)
        # Grader reads /output as a different user; 0600/0660 output
        # fails run_completes, so force world-readable.
        os.chmod(target, 0o644)
        print(f"copied PREDICTED.json to {target}")
    else:
        # Bind not done yet (pre-submit local test). Write an explicit
        # placeholder so the entrypoint still produces the expected file;
        # the final submitted commit carries the real signed receipt.
        placeholder = {
            "status": "bind_pending",
            "competition": "predicted-crypto-week-02",
            "note": "PREDICTED.json bind receipt not yet created",
        }
        target.write_text(json.dumps(placeholder, indent=2) + "\n")
        os.chmod(target, 0o644)
        print(f"PREDICTED.json absent; wrote bind-pending placeholder to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
