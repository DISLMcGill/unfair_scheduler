"""Edge cases of the scheduler: the loader's lifecycle."""

import json
import subprocess
import threading

import pytest

from ufs import REPO, skip
from ufs import sched as scx
from ufs.cgroups import in_cgroup
from ufs.stats import BPFTOOL

pytestmark = pytest.mark.quick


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
