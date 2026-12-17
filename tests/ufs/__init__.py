"""Helper library for the UFS (scx_weightedcg) test suite.

The modules wrap what the old tests/*.sh scripts did by hand: cgroups, the
loader, the BPF statistics, workloads, measurements and PostgreSQL sessions.
See tests/README.md.
"""

import os
from pathlib import Path

import pytest

# The repository whose scheduler is tested (UFS_REPO: a copy of it).
REPO = Path(os.environ.get("UFS_REPO", Path(__file__).resolve().parents[2]))


def skip(reason: str):
    """Skip the test, or fail it with UFS_REQUIRE=1 (CI): a missing tool or
    kernel feature must not turn into a green run."""
    if os.environ.get("UFS_REQUIRE"):
        pytest.fail(f"required, but missing: {reason}", pytrace=False)
    pytest.skip(reason)
