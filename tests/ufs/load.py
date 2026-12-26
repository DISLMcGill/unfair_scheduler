"""Workloads: busy loops, bursty tasks, short-lived processes, stress-ng, schbench."""

import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager

from . import skip
from .cgroups import Cgroup, in_cgroup
from .measure import SchedStat, voluntary_switches

# Every workload ends by itself after UFS_LOAD_MAX_S (default 900 s): if the
# driver hangs, time-sensitive busy loops would otherwise starve the background tier (sshd too)
# forever. bash checks $SECONDS without forking.
LOAD_MAX_S = int(os.environ.get("UFS_LOAD_MAX_S", 900))


def busy(max_s: int = LOAD_MAX_S):
    return ["bash", "-c", "while [ $SECONDS -lt $1 ]; do :; done", "bash", str(max_s)]


def bursty(max_s: int = LOAD_MAX_S, iterations: int = 20000):
    """CPU bursts of a few ms with short sleeps, like the CPU-bursty clients of the paper."""
    return ["bash", "-c", "while [ $SECONDS -lt $1 ]; do i=0; while [ $i -lt $2 ]; do i=$((i+1)); done; "
            "sleep 0.005; done", "bash", str(max_s), str(iterations)]


BUSY = busy()
BURSTY = bursty()


def nproc() -> int:
    return len(os.sched_getaffinity(0))


class Procs:
    """A group of processes that is always cleaned up."""

    def __init__(self):
        self.procs = []

    @property
    def pids(self):
        return [p.pid for p in self.procs]

    def start(self, cg: Cgroup, argv, n=1, **kw):
        kw.setdefault("stdout", subprocess.DEVNULL)
        kw.setdefault("stderr", subprocess.DEVNULL)
        new = [in_cgroup(cg, argv, **kw) for _ in range(n)]
        self.procs += new
        return new

    def wait_in(self, cg: Cgroup, timeout=5.0):
        """Wait until every process has moved itself into cg."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if set(self.pids) <= set(cg.procs()) or any(p.poll() is not None for p in self.procs):
                return
            time.sleep(0.01)

    def wait_busy(self, ms=50, timeout=30.0):
        """Wait until every process has used MS of CPU time without sleeping. One that starts
        still reads files, in a VM for up to a second."""
        end = time.monotonic() + timeout
        for pid in self.pids:
            sleeps, cpu_ns = -1, 0
            while True:
                now, n = SchedStat.of(pid).cpu_ns, voluntary_switches(pid)
                if n != sleeps:
                    sleeps, cpu_ns = n, now
                elif now - cpu_ns >= ms * 1e6:
                    break
                assert time.monotonic() < end, f"process {pid} is not busy after {timeout:.0f} s"
                time.sleep(0.01)

    STOP_TIMEOUT_S = 60

    def stop(self, sig=signal.SIGKILL):
        """Signal all processes and reap them.

        A killed process must still run to exit. A background process that is starved
        by time-sensitive load therefore never exits while that load runs: stop time-sensitive load
        first (outer `with` for time-sensitive, or explicit order). Instead of waiting
        until the load's own cap (UFS_LOAD_MAX_S), give up after
        STOP_TIMEOUT_S and fail loudly."""
        for p in self.procs:
            if p.poll() is None:
                try:
                    p.send_signal(sig)
                except ProcessLookupError:
                    pass
        end = time.monotonic() + self.STOP_TIMEOUT_S
        stuck = []
        for p in self.procs:
            try:
                p.wait(max(0.1, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                p.kill()
                stuck.append(p.pid)
        self.procs = []
        if stuck:
            raise RuntimeError(
                f"processes {stuck} did not exit {self.STOP_TIMEOUT_S} s after SIGKILL: "
                "starved background tasks? Stop time-sensitive load before background load")


# A process that switches its own CPU mask every ~0.5 ms between single CPUs,
# neighbor pairs and all CPUs, and sleeps now and then so that it also wakes
# up. Tasks of one cgroup with different, changing masks.
AFFINITY_HOPPER = r"""
import os, random, sys, time
cpus = sorted(os.sched_getaffinity(0))
masks = [{c} for c in cpus] + [set(cpus[i:i + 2]) for i in range(len(cpus) - 1)] + [set(cpus)]
rng = random.Random(os.getpid())
end = time.monotonic() + float(sys.argv[1])
n = 0
while time.monotonic() < end:
    os.sched_setaffinity(0, rng.choice(masks))
    n += 1
    t = time.monotonic() + 0.0005
    while time.monotonic() < t:
        pass
    if rng.random() < 0.3:
        time.sleep(0.0002)
print(n)
"""


def affinity_hopper(max_s: float):
    """argv of one AFFINITY_HOPPER process that ends after MAX_S seconds and
    prints how often it changed its mask."""
    return [sys.executable, "-c", AFFINITY_HOPPER, str(max_s)]


@contextmanager
def busy_loops(cg: Cgroup, n: int, argv=BUSY):
    procs = Procs()
    try:
        procs.start(cg, argv, n)
        procs.wait_in(cg)
        yield procs
    finally:
        procs.stop()


def have(tool: str) -> bool:
    return shutil.which(tool) is not None


def require(tool: str):
    if not have(tool):
        skip(f"{tool} not installed")


def stress_ng(cg: Cgroup, seconds: int, workers: int = None, extra=()):
    """stress-ng with CPU workers (-c), fork workers (-f) and one worker that
    changes its own CPU affinity as fast as it can (--affinity), which exercises
    the cpumask handling of the scheduler. Modeled on the stress-ng load the
    upstream scx CI runs against its schedulers."""
    n = workers or nproc()
    argv = ["stress-ng", "-t", str(seconds), "--aggressive", "-M", "-c", str(n), "-f", str(n),
            "--affinity", "1", "--affinity-delay", "1", "--affinity-pin", *extra]
    return in_cgroup(cg, argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

