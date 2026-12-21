"""Pytest gate for the baseline evaluation suite.

Runs ``evals/run_all_evals`` inside the CI test phase so a regression in any
baseline eval (Phase 1: multi-turn state, HITL recovery, sandbox escapes,
tenant isolation, usage dedup, unread JOIN; Phase 2: device RPC cross-node,
exactly-once automations, dream DLQ, SSRF guard, MCP tier isolation, webhook
ingress) fails the PR.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from evals.ovo_evals import run_all_evals  # noqa: E402


@pytest.mark.slow
@pytest.mark.asyncio
async def test_baseline_evals_all_pass() -> None:
    results = await run_all_evals()
    failures = [r for r in results if not r.passed]
    summary = "\n".join(
        f"  [{'PASS' if r.passed else 'FAIL'}] {r.name}: {r.detail}" for r in results
    )
    assert not failures, f"baseline eval failures:\n{summary}"
    assert len(results) == 13, f"expected 13 baseline evals, got {len(results)}"
