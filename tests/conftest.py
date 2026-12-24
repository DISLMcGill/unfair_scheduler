"""Fixtures of the UFS test suite. See tests/README.md.

Run as root, with nothing else calling sudo during a test: sudo -E pytest -m quick
"""

import os
import re
import shutil
import time
import warnings
from pathlib import Path

import pytest

from ufs import REPO, skip
from ufs import sched as scx
from ufs.cgroups import Layout
from ufs.sched import Scheduler
from ufs.load import nproc
from ufs.stats import BPFTOOL, Stats, driver_counter_leak

SESSION_TS = time.strftime("%Y%m%d-%H%M%S")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, "rep_" + rep.when, rep)


@pytest.fixture(scope="session")
def artifacts_root():
    root = Path(os.environ.get("UFS_ARTIFACTS", REPO / "results" / "tests" / SESSION_TS))
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture
def artifacts(request, artifacts_root):
    """A directory for the logs of this test (loader, kernel, workloads)."""
    d = artifacts_root / re.sub(r"[^A-Za-z0-9_.-]+", "_", request.node.nodeid)
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture(scope="session")
def system():
    """Root, sched_ext and the cgroup layout; the driver itself runs in the time-sensitive tier."""
    if os.geteuid() != 0:
        skip("needs root: sudo -E pytest ...")
    if not scx.sched_ext_available():
        skip("kernel without sched_ext (CONFIG_SCHED_CLASS_EXT): use make vm-test")
    # sudo -E keeps the caller's PATH, which on Debian lacks the sbin
    # directories (bpftool).
    path = os.environ.get("PATH", "").split(":")
    os.environ["PATH"] = ":".join(path + [d for d in ("/usr/local/sbin", "/usr/sbin", "/sbin") if d not in path])
    layout = Layout().setup()
    layout.move_self_to_sens()
    yield layout
    layout.teardown()


@pytest.fixture
def layout(system):
    return system


@pytest.fixture
def scheduler(request, system, artifacts):
    """The loaded scheduler. Loader options: @pytest.mark.loader_args(...).

    After the test, the scheduler must still be loaded: an ejection fails the
    test even if the test body did not check for it. After a passed test, its
    per-CPU task counters must be at rest too, if bpftool is available: a
    leaked count keeps a CPU in the time-sensitive class for good.
    @pytest.mark.known_counter_leak("why") turns a leak into a warning.
    """
    marker = request.node.get_closest_marker("loader_args")
    s = Scheduler(artifacts, marker.args if marker else ())
    s.start()
    yield s
    why = s.problems()
    report = s.exit_report() if why else ""
    rep = getattr(request.node, "rep_call", None)
    # the per-CPU counters must be at rest once the test's load is gone
    leak = None
    if not why and s.proc is not None and rep is not None and rep.passed and shutil.which(BPFTOOL):
        leak, first = driver_counter_leak(nproc(), system.hw, system.bg)
        if first is not None and leak is None:
            request.node.user_properties.append(("counter_check_cleared_outside_sens", str(first)))
    s.stop()
    if why and rep is not None and rep.passed:
        pytest.fail(f"scheduler ejected during the test: {'; '.join(why)}\n{report}", pytrace=False)
    if leak:
        msg = f"per-CPU task counters not at rest after the test (leak): {leak}"
        known = request.node.get_closest_marker("known_counter_leak")
        if known:
            request.node.user_properties.append(("counter_leak", str(leak)))
            warnings.warn(f"{known.args[0]}: {msg}")
        else:
            pytest.fail(msg, pytrace=False)


@pytest.fixture
def stats(scheduler):
    if shutil.which(BPFTOOL) is None:
        skip(f"{BPFTOOL} not found (set BPFTOOL)")
    return Stats(scheduler.repo / "scx_weightedcg.h")

