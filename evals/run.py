"""Baseline eval suite runner — ``uv run python evals/run.py``.

Exit code 0 when every eval passes, 1 otherwise. Runs against the real
infrastructure configured by ``OVO_*`` environment variables (same defaults
as the server).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# Make the sibling eval package importable when run as a script.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from evals.ovo_evals import run_all_evals  # noqa: E402


def main() -> int:
    results = asyncio.run(run_all_evals())
    width = max(len(r.name) for r in results) + 2
    failures = 0
    print("=" * 72)
    print("OpenOctopus v2 — baseline evaluation suite")
    print("=" * 72)
    for result in results:
        status = "PASS" if result.passed else "FAIL"
        if not result.passed:
            failures += 1
        print(f"[{status}] {result.name:<{width}} {result.duration_ms:8.1f}ms  {result.detail}")
    print("-" * 72)
    print(f"{len(results) - failures}/{len(results)} evals passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
