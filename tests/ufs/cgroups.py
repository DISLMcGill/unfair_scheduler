"""cgroup v2 helpers.

The scheduler treats a task as time-sensitive if its cgroup or one above it
is named "hw" or "hw_*" (SENS_NAMES_DEFAULT, scx_weightedcg.h). All test cgroups
live below CG_PARENT, which must not have such a name:

    ufstest/hw   time-sensitive: the test driver (pytest) and time-sensitive workloads
    ufstest/bg   background workloads
    ufstest/pg   background: for a PostgreSQL postmaster, so new backends are background
"""

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

CG_ROOT = Path("/sys/fs/cgroup")
CG_PARENT = CG_ROOT / "ufstest"
SENS_NAMES = ("hw", "sensitive")


def is_sens_name(path: Path) -> bool:
    """The scheduler's default rule (SENS_NAMES_DEFAULT): "hw", "hw_*", the same with
    "sensitive", and everything below."""
    return (any(part == name or part.startswith(name + "_") for part in path.parts for name in SENS_NAMES)
            and not any("user.slice" in part for part in path.parts))


def _enable_controllers(cg: Path, controllers=("cpu", "cpuset")):
    have = (cg / "cgroup.controllers").read_text().split()
    want = [c for c in controllers if c in have]
    if want:
        (cg / "cgroup.subtree_control").write_text(" ".join("+" + c for c in want))


class Cgroup:
    def __init__(self, path: Path):
        self.path = Path(path)

    def __repr__(self):
        return f"Cgroup({self.path.relative_to(CG_ROOT)})"

    @property
    def name(self):
        return self.path.name

    @property
    def is_sens(self):
        return is_sens_name(self.path)

    def create(self, weight=None, cpus=None):
        self.path.mkdir(exist_ok=True)
        if weight is not None:
            self.set_weight(weight)
        if cpus is not None:
            (self.path / "cpuset.cpus").write_text(cpus)
        return self

    def child(self, name: str, weight=None, cpus=None) -> "Cgroup":
        """A cgroup below this one, with the cpu and cpuset controllers. This
        cgroup must have no processes of its own (cgroup v2)."""
        _enable_controllers(self.path)
        return Cgroup(self.path / name).create(weight=weight, cpus=cpus)

    def set_weight(self, weight: int):
        (self.path / "cpu.weight").write_text(str(weight))

    def add(self, pid: int):
        (self.path / "cgroup.procs").write_text(str(pid))

    def procs(self):
        try:
            return [int(p) for p in (self.path / "cgroup.procs").read_text().split()]
        except FileNotFoundError:
            return []

    def usage_usec(self) -> int:
        """CPU time of all tasks in the cgroup (cpu.stat usage_usec)."""
        for line in (self.path / "cpu.stat").read_text().splitlines():
            key, val = line.split()
            if key == "usage_usec":
                return int(val)
        raise RuntimeError(f"no usage_usec in {self.path}/cpu.stat")

    def kill_all(self, timeout=5.0):
        kill = self.path / "cgroup.kill"
        if kill.exists():
            kill.write_text("1")
        else:
            for pid in self.procs():
                try:
                    os.kill(pid, 9)
                except ProcessLookupError:
                    pass
        end = time.monotonic() + timeout
        while self.procs() and time.monotonic() < end:
            time.sleep(0.02)

    def remove(self, retries=50):
        """rmdir, killing what is left. Children first."""
        if not self.path.exists():
            return
        for child in [p for p in self.path.iterdir() if p.is_dir()]:
            Cgroup(child).remove(retries)
        self.kill_all()
        for _ in range(retries):
            try:
                self.path.rmdir()
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(0.05)
        self.path.rmdir()


class Layout:
    """The cgroups of a test session (see the module docstring)."""

    def __init__(self, parent: Path = CG_PARENT):
        self.parent = Cgroup(parent)
        self.hw = Cgroup(parent / "hw")
        self.bg = Cgroup(parent / "bg")
        self.pg = Cgroup(parent / "pg")
        self._origin = None

    def setup(self):
        _enable_controllers(CG_ROOT)
        self.parent.create()
        _enable_controllers(self.parent.path)
        for cg in (self.hw, self.bg, self.pg):
            cg.create()
        assert self.hw.is_sens and not self.bg.is_sens and not self.pg.is_sens
        return self

    def child(self, name: str, weight=None, cpus=None) -> Cgroup:
        """A further test cgroup below the parent; time-sensitive if its name is "hw" or "hw_*"."""
        return Cgroup(self.parent.path / name).create(weight=weight, cpus=cpus)

    def move_self_to_sens(self):
        """Run the test driver in the time-sensitive tier: a background driver is starved under
        time-sensitive saturation, and then cannot measure or stop anything."""
        self._origin = _own_cgroup()
        self.hw.add(os.getpid())

    def teardown(self):
        if self._origin is not None:
            try:
                self._origin.add(os.getpid())
            except OSError:
                CG_ROOT.joinpath("cgroup.procs").write_text(str(os.getpid()))
        self.parent.remove()


def _own_cgroup() -> Cgroup:
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            return Cgroup(CG_ROOT / line[3:].lstrip("/"))
    raise RuntimeError("cgroup v2 is not mounted")


def cgroup_of(pid: int) -> str:
    for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            return line[3:]
    return "?"


def in_cgroup(cg: Cgroup, argv, deathsig="KILL", **popen_kwargs) -> subprocess.Popen:
    """Start argv in cg.

    The child stops itself before exec; the test driver (time-sensitive) moves it into the
    cgroup and continues it. A task must never move *itself* out of the time-sensitive
    tier: it would turn background inside the cgroup.procs write, while it holds
    cgroup_threadgroup_rwsem, and starve there under time-sensitive saturation. Every
    fork() in the system, the driver's included, then blocks on that lock.
    (preexec_fn is no alternative: the driver runs reader threads.)

    With deathsig, the process gets that signal when the driver dies, so a
    crashed test run leaves no time-sensitive load behind.
    """
    prefix = ["setpriv", "--pdeathsig", deathsig, "--"] if deathsig and shutil.which("setpriv") else []
    p = subprocess.Popen(["sh", "-c", 'kill -STOP $$; exec "$@"', "sh", *prefix, *argv], **popen_kwargs)
    end = time.monotonic() + 10
    while _state(p.pid) != "T":
        if p.poll() is not None or time.monotonic() > end:
            p.kill()
            raise RuntimeError(f"{argv[0]} did not stop before exec")
        time.sleep(0.001)
    cg.add(p.pid)
    os.kill(p.pid, signal.SIGCONT)
    return p


def _state(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, IndexError):
        return ""
