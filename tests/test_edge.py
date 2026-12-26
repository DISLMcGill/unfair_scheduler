"""Edge cases of the scheduler: cgroup naming and nesting, the loader's lifecycle."""

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from ufs import REPO, limits, skip
from ufs import sched as scx
from ufs.cgroups import in_cgroup
from ufs.load import BUSY, Procs, busy_loops, nproc
from ufs.measure import cpu_over
from ufs.stats import BPFTOOL

pytestmark = pytest.mark.quick


def _assert_runs(cpu_s, elapsed, what, share=None):
    share = limits.RUNS_SHARE if share is None else share
    assert cpu_s >= share * elapsed, f"{what} got {cpu_s:.3f}s of CPU in {elapsed:.1f}s"


def _assert_starved(cpu_s, what):
    assert cpu_s * 1e6 < limits.STARVED_CPU_US, f"{what} got {cpu_s * 1e3:.1f}ms of CPU under time-sensitive saturation"


# -- cgroup naming and nesting ------------------------------------------------

def test_sens_grandchild_of_sens_cgroup(scheduler, layout, record_property):
    """A cgroup below a time-sensitive cgroup's child (hw_top/mid/leaf) is time-sensitive like its
    ancestors: a time-sensitive service that creates sub-cgroups (containers,
    systemd units with delegation) must not lose its tier."""
    top = layout.child("hw_top")
    bg = Procs()
    try:
        leaf = top.child("mid").child("leaf")
        bg.start(layout.bg, BUSY)  # a background loop for comparison
        bg.wait_in(layout.bg)
        # the deep loop is stopped after the time-sensitive loops: if it is background, it starves
        with busy_loops(leaf, 1) as deep:
            (pid,) = deep.pids
            with busy_loops(layout.hw, nproc()):
                time.sleep(0.5)
                cpu, elapsed = cpu_over([pid], 3)
                scheduler.assert_healthy()
    finally:
        bg.stop()
        top.remove()
    record_property("leaf_cpu_ms", round(cpu[pid] * 1e3, 1))
    _assert_runs(cpu[pid], elapsed, "the loop in hw_top/mid/leaf")


@pytest.mark.parametrize("path", ["thwart", "hwclock.service", "user.slice/hw"])
def test_not_sens_by_name(scheduler, layout, path, record_property):
    """Only "hw" and "hw_*" are time-sensitive, and nothing below user.slice, where users
    create cgroups with any name."""
    top = cg = layout.child(path.split("/")[0])
    bg = Procs()
    try:
        for name in path.split("/")[1:]:
            cg = cg.child(name)
        bg.start(cg, BUSY)
        bg.wait_in(cg)
        with busy_loops(layout.hw, nproc()):
            time.sleep(0.5)
            cpu, _ = cpu_over(bg.pids, 3)
            scheduler.assert_healthy()
    finally:
        bg.stop()  # after the time-sensitive loops: a starved background task cannot exit
        top.remove()
    (cpu_s,) = cpu.values()
    record_property("cpu_ms", round(cpu_s * 1e3, 1))
    _assert_starved(cpu_s, f"the loop in {path}")


@pytest.mark.loader_args("-r", "hw,fast*,-slow")
def test_sens_names_option(scheduler, layout, record_property):
    """-r names the time-sensitive cgroups: fastlane is time-sensitive, fastlane/slow is not."""
    top = layout.child("fastlane")
    bg = Procs()
    try:
        slow = top.child("slow")
        (bg_pid,) = (p.pid for p in bg.start(slow, BUSY))
        bg.wait_in(slow)
        leaf = top.child("leaf")
        with busy_loops(layout.hw, nproc()), busy_loops(leaf, 1) as sens:
            (sens_pid,) = sens.pids
            time.sleep(0.5)
            cpu, elapsed = cpu_over([sens_pid, bg_pid], 3)
            scheduler.assert_healthy()
    finally:
        bg.stop()
        top.remove()
    record_property("cpu_ms", {"time-sensitive": round(cpu[sens_pid] * 1e3, 1), "background": round(cpu[bg_pid] * 1e3, 1)})
    _assert_runs(cpu[sens_pid], elapsed, "the loop in fastlane/leaf")
    _assert_starved(cpu[bg_pid], "the loop in fastlane/slow")


# -- the loader ----------------------------------------------------------------

def test_load_while_cgroups_are_removed(scheduler, layout, record_property):
    """The scheduler loads while other processes create and remove cgroups.
    The kernel still calls cgroup_init() for a cgroup whose removal has begun."""
    stop = threading.Event()
    removed = [0] * 4

    def churn(i):
        while not stop.is_set():
            cg = layout.child(f"churn{i}")
            in_cgroup(cg, ["true"]).wait()
            cg.remove()
            removed[i] += 1

    threads = [threading.Thread(target=churn, args=(i,)) for i in range(len(removed))]
    for t in threads:
        t.start()
    try:
        for _ in range(20):
            scheduler.stop()
            scheduler.start()
            scheduler.assert_healthy("after a load during cgroup removals")
    finally:
        stop.set()
        for t in threads:
            t.join()
    record_property("cgroups_removed", sum(removed))


def test_load_with_a_zombie_in_a_removed_cgroup(scheduler, layout):
    """A process has ended, but its parent has not collected it, and its cgroup is gone.
    Up to Linux 6.18, the kernel still calls init_task() for it when a scheduler loads."""
    cg = layout.child("zombie")
    zombie = in_cgroup(cg, ["true"])
    try:
        while Path(f"/proc/{zombie.pid}/stat").read_text().rsplit(") ", 1)[1][0] != "Z":
            time.sleep(0.01)
        cg.remove()
        scheduler.stop()
        scheduler.start()
        scheduler.assert_healthy("after a load with a zombie in a removed cgroup")
    finally:
        zombie.wait()
    scheduler.assert_healthy("after the zombie is gone")


def _pinned_map_id(path):
    r = subprocess.run([BPFTOOL, "-j", "map", "show", "pinned", path], capture_output=True, text=True)
    return json.loads(r.stdout)["id"] if r.returncode == 0 else None


def test_second_loader_is_refused(scheduler, record_property):
    """A second loader fails while the scheduler runs, and leaves the running
    scheduler alone, including the pin of its lock-hint ring buffer
    (LOCK_HINTING builds), which PostgreSQL opens by its path."""
    if subprocess.run(["sh", "-c", f"command -v {BPFTOOL}"], capture_output=True).returncode:
        skip(f"{BPFTOOL} not found (set BPFTOOL)")
    path = "/sys/fs/bpf/postgres_rb"
    before = _pinned_map_id(path)
    r = subprocess.run([str(REPO / scx.LOADER)], cwd=REPO, capture_output=True, text=True, timeout=30)
    after = _pinned_map_id(path)
    record_property("second_loader", f"exit {r.returncode}: {(r.stdout + r.stderr)[-300:]}")
    record_property("postgres_rb_ids", [before, after])
    assert r.returncode != 0, "a second loader started"
    scheduler.assert_healthy()
    assert after == before, f"the pin {path} moved from map {before} to {after}, a map no scheduler uses"
