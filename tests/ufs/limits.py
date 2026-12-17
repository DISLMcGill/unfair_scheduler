"""Pass/fail thresholds, in one place.

In a VM, vCPU steal and timer noise distort timing, so the timing limits are
looser there. Invariants that are not about timing (no ejection, a starved
task makes no progress) are the same everywhere.
"""

import os
from pathlib import Path


def in_vm() -> bool:
    if os.environ.get("UFS_TEST_VM") is not None:
        return os.environ["UFS_TEST_VM"] not in ("", "0")
    try:
        return " hypervisor" in Path("/proc/cpuinfo").read_text()
    except OSError:
        return False


VM = in_vm()


def env_int(name, default):
    return int(os.environ.get(name, default))


# The loader prints statistics every 2 s; under saturation at least this share
# of the expected blocks must arrive.
LOADER_BLOCKS = 0.6
