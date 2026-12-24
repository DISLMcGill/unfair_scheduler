"""Basic behavior of the scheduler: loader options. Each test takes less than
a minute."""

import subprocess
import time

import pytest

from ufs import REPO, skip
from ufs import sched as scx
from ufs.load import busy_loops, nproc

pytestmark = pytest.mark.quick


@pytest.mark.parametrize("args", [
    ["-G", "20001"],
    ["-G", "-1"],
    ["-G", "abc"],
    ["-G", "10s"],
    ["-G", ""],
    ["-x"],
], ids=["-G 20001", "-G -1", "-G abc", "-G 10s", "-G empty", "-x"])
def test_invalid_loader_options(system, args):
    """The loader rejects bad options before it loads anything. A guard above
    20 s, plus the 5 s timer period, would come too close to the kernel's 30 s
    watchdog."""
    binary = REPO / scx.LOADER
    if not binary.exists():
        skip(f"{binary} not built: run 'make build loader'")
    r = subprocess.run([str(binary), *args], cwd=REPO, capture_output=True, text=True, timeout=10)
    assert r.returncode != 0, f"the loader accepted {args}:\n{r.stdout}{r.stderr}"
    assert scx.state() == "disabled"


@pytest.mark.parametrize("guard_ms", [
    pytest.param("0", marks=pytest.mark.loader_args("-G", "0"), id="off"),
    pytest.param("20000", marks=pytest.mark.loader_args("-G", "20000"), id="max"),
])
def test_guard_setting(scheduler, layout, guard_ms):
    """The scheduler runs with the guard off and at its maximum, and uses the
    value given."""
    scheduler.counters()
    assert f"starve_guard={guard_ms}ms" in scheduler.out.text()
    with busy_loops(layout.bg, nproc()), busy_loops(layout.hw, nproc()):
        time.sleep(4)
        scheduler.assert_healthy()
