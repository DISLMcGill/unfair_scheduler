"""Load, unload, and a generic stress mix modeled on the upstream scx CI."""

import os
import shutil
import subprocess
import sys
import time

import pytest

from ufs import sched as scx
from ufs import skip
from ufs.cgroups import Cgroup
from ufs.load import Procs, busy_loops, have, nproc, require, stress_ng
from ufs.stats import BPFTOOL

pytestmark = pytest.mark.quick


def test_required_tools():
    """With UFS_REQUIRE=1 (CI), the optional tools are there: the tests that need
    them fail instead of skipping, but an xfail test would hide that."""
    if not os.environ.get("UFS_REQUIRE"):
        skip("only with UFS_REQUIRE=1")
    missing = [t for t in ("stress-ng",) if not have(t)] + ([BPFTOOL] if not shutil.which(BPFTOOL) else [])
    assert not missing, f"not installed: {missing}"


def test_load_unload(scheduler):
    scheduler.assert_healthy()
    scheduler.stop()
    assert scx.state() == "disabled"


FORKS_IN_NEW_CGROUPS = """
import os, signal, sys
stop, forks, failed, old = [], 0, [], None
signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
print("running", flush=True)
while not stop:
    new = f"{sys.argv[1]}/{forks}"
    os.mkdir(new)
    open(new + "/cgroup.procs", "w").write("0")
    if old:
        os.rmdir(old)
    old = new
    try:
        pid = os.fork()
        if not pid:
            os._exit(0)
        os.waitpid(pid, 0)
    except OSError as e:
        failed.append(str(e))
    forks += 1
print(forks, failed)
"""


def test_fork_in_a_new_cgroup_while_unloading(scheduler, layout, record_property):
    """The scheduler doesn't hear of a cgroup that is created while it unloads. New processes must
    start there nevertheless; systemd could not start a service."""
    top = layout.child("new")
    top.child("first")  # switches the cpu controller on
    p = subprocess.Popen([sys.executable, "-c", FORKS_IN_NEW_CGROUPS, str(top.path)], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline() == "running\n"
        for _ in range(10):
            time.sleep(0.5)
            scheduler.assert_healthy()
            scheduler.restart()
        p.terminate()
        forks, failed = p.communicate(timeout=30)[0].split(maxsplit=1)
    finally:
        p.kill()
        p.wait()
    record_property("forks", int(forks))
    assert failed.strip() == "[]"
    scheduler.assert_healthy()


def test_restart_under_load(scheduler, layout):
    """Load and unload repeatedly while time-sensitive and background tasks run:
    init_task/exit_task, cgroup_init/exit for existing cgroups, and the re-pinning of the hint
    maps."""
    # background first: `with` exits in reverse order, so the time-sensitive loops stop first and
    # the background loops can run to exit (Procs.stop).
    with busy_loops(layout.bg, nproc()), busy_loops(layout.hw, nproc()):
        for i in range(5):
            time.sleep(2)
            scheduler.assert_healthy(f"in cycle {i}")
            scheduler.restart()
        time.sleep(2)
        scheduler.assert_healthy()


@pytest.mark.xfail(reason="a background task starved inside an RCU read-side section can stall RCU", strict=False)
def test_stress_ng_mix(scheduler, layout, artifacts):
    """stress-ng (CPU and fork workers, and one worker that keeps changing its
    affinity) in both tiers for 31 s, modeled on the upstream scx CI load."""
    require("stress-ng")
    procs = [stress_ng(layout.hw, 31), stress_ng(layout.bg, 31)]
    for i, p in enumerate(procs):
        out, _ = p.communicate(timeout=120)
        (artifacts / f"stress-ng-{i}.log").write_bytes(out)
    scheduler.assert_healthy()


def test_warning_without_cpu_controller(scheduler, layout):
    """The scheduler doesn't see a cgroup without the cpu controller. The loader says so, once, and
    not for an empty one or one that is not time-sensitive."""
    top = layout.child("nocpu")
    cgroups = [Cgroup(top.path / name).create() for name in ("hw", "hw_empty", "lw")]
    warned = lambda name: scheduler.out.text().count(f"WARNING: {top.path}/{name} has no cpu controller")
    loops = Procs()
    try:
        for cg in (cgroups[0], cgroups[2]):
            loops.start(cg, ["sleep", "60"])
        end = time.monotonic() + 15
        while not warned("hw") and time.monotonic() < end:
            time.sleep(0.2)
        time.sleep(12)  # the loader looks every 10 s
        assert [warned(name) for name in ("hw", "hw_empty", "lw")] == [1, 0, 0]
        scheduler.assert_healthy()
    finally:
        loops.stop()
        top.remove()
