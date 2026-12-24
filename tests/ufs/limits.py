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


# An RCU grace period under time-sensitive saturation on every CPU: measured 0.04-0.08 s in a VM.
KTHREAD_WAIT_S = 2.0 if VM else 1.0

# Seconds of time-sensitive saturation; > 30 s is needed to hit the kernel's watchdog limit.
SATURATION_S = env_int("UFS_SATURATION_S", 45)
GUARD_DUR_S = env_int("UFS_GUARD_DUR_S", 120)

# A starved background task that is only touched by the guard: measured 134-254 us
# in total over 120 s (12-13 touches of ~20 us) with a 1 s guard period.
STARVED_CPU_US = 5_000 if VM else 2_000

# A busy loop that should run, while it shares its CPU with at most one other
# busy loop: at least this share of one CPU (expected: 0.5 or more). The
# basic tests use it to tell "runs" from "starved", not to measure fairness.
RUNS_SHARE = 0.2 if VM else 0.3

# The loader prints statistics every 2 s; under saturation at least this share
# of the expected blocks must arrive.
LOADER_BLOCKS = 0.6
