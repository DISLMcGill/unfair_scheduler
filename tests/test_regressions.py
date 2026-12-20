"""Regression tests for fixed scheduler bugs: each test failed (most by
ejecting the scheduler) before its fix."""

import ctypes
import platform
import subprocess
import threading
import time

import pytest

from ufs import limits, skip
from ufs.load import BUSY, Procs, affinity_hopper, busy, busy_loops, nproc, require, stress_ng
from ufs.measure import SchedStat, Window


@pytest.mark.quick
def test_cgroup_churn(scheduler, layout):
    """Short-lived cgroups whose CPU-bound tasks exit right before the rmdir.
    Before the cgv_node stash moved into the cgroup's storage, this ejected
    the scheduler after 11 cgroups ("unexpected !NULL cgv_node stash")."""
    n = limits.env_int("UFS_CHURN_N", 300)
    for i in range(n):
        cg = layout.child(f"churn{i}")
        procs = Procs()
        procs.start(cg, ["timeout", "0.05", *BUSY], 4)
        for p in procs.procs:
            p.wait()
        cg.remove()
        if i % 10 == 9 or i == n - 1:
            scheduler.assert_healthy(f"after {i + 1} cgroups")


# membarrier(MEMBARRIER_CMD_GLOBAL) returns only after an RCU grace period (synchronize_rcu()).
# A grace period ends only when the RCU kthreads have run, so the time of the call shows whether
# kernel threads get CPU time under RT saturation.
SYS_MEMBARRIER = {"x86_64": 324, "aarch64": 283}
MEMBARRIER_CMD_QUERY, MEMBARRIER_CMD_GLOBAL = 0, 1


@pytest.mark.quick
def test_kthreads_run_under_rt_saturation(scheduler, layout, record_property):
    """An RCU grace period, which needs the RCU kthreads, ends while RT busy
    loops saturate every CPU. With kernel threads in the BK tier, it waited for
    the end of the saturation; after 21 s RCU reported a stall."""
    nr = SYS_MEMBARRIER.get(platform.machine())
    if nr is None:
        skip(f"no membarrier syscall number for {platform.machine()}")
    libc = ctypes.CDLL(None, use_errno=True)
    cmds = libc.syscall(nr, MEMBARRIER_CMD_QUERY, 0, 0)
    if cmds < 0 or not cmds & MEMBARRIER_CMD_GLOBAL:
        skip("membarrier(MEMBARRIER_CMD_GLOBAL) not available (nohz_full?)")
    done = threading.Event()

    def grace_period():
        libc.syscall(nr, MEMBARRIER_CMD_GLOBAL, 0, 0)
        done.set()

    with busy_loops(layout.hw, nproc()):
        time.sleep(0.5)
        t0 = time.monotonic()
        # a thread: synchronize_rcu() cannot be interrupted, and returns once the loops stop
        threading.Thread(target=grace_period, daemon=True).start()
        ok = done.wait(limits.KTHREAD_WAIT_S)
        waited = time.monotonic() - t0
    record_property("grace_period_s", round(waited, 3))
    assert ok, f"no RCU grace period in {waited:.1f}s of RT saturation: kernel threads starve"


@pytest.mark.long
def test_rt_saturation_beyond_watchdog(scheduler, layout):
    """RT busy loops on every CPU for longer than the kernel's 30 s limit.
    Kernel threads (sched_ext watchdog worker, RCU) must keep running, and
    starved BK tasks must be touched in time."""
    with busy_loops(layout.hw, nproc()):
        end = time.monotonic() + limits.SATURATION_S
        while time.monotonic() < end:
            time.sleep(1)
            scheduler.assert_healthy("during RT saturation")


@pytest.mark.long
def test_starvation_guard(scheduler, layout, record_property):
    """RT busy loops saturate all CPUs for UFS_GUARD_DUR_S (default 120 s),
    far beyond the kernel's 30 s limit. The scheduler is not ejected, and a
    starved BK busy loop is touched but gets no real CPU time."""
    dur = limits.GUARD_DUR_S
    bk_loop, rt = Procs(), Procs()
    try:
        bk_loop.start(layout.bk, BUSY)
        bk_loop.wait_in(layout.bk)
        pid = bk_loop.pids[0]
        guard0 = scheduler.counters()["STARVE"]

        rt.start(layout.hw, busy(dur + 300), nproc())
        t_start = time.monotonic()
        time.sleep(1)
        before = SchedStat.of(pid)
        while time.monotonic() - t_start < dur:
            time.sleep(1)
            scheduler.assert_healthy(f"{time.monotonic() - t_start:.0f}s into the saturation")
        after = SchedStat.of(pid)
        guard1 = scheduler.counters()["STARVE"]
        rt.stop()

        touches = guard1["touch"] - guard0["touch"]
        record_property("touches", touches)
        d = after - before
        record_property("BK loop during saturation", str(d))
        assert d.cpu_ns / 1000 < limits.STARVED_CPU_US, f"the BK loop ran during RT saturation: {d}"
        assert touches > 0, "the starvation guard touched no task"
    finally:
        rt.stop()
        bk_loop.stop()


@pytest.mark.long
def test_loader_reports_under_saturation(scheduler, layout):
    """The loader is RT, so its statistics keep coming under RT saturation."""
    dur = 20
    with busy_loops(layout.hw, nproc()):
        t0 = time.monotonic()
        time.sleep(dur)
        blocks = scheduler.out.seq_times(since=t0)
    expected = dur / 2  # one block every 2 s
    assert len(blocks) >= limits.LOADER_BLOCKS * expected, f"{len(blocks)} statistics blocks in {dur}s"


@pytest.mark.quick
def test_mixed_masks_in_one_rt_cgroup(scheduler, layout, record_property):
    """Two processes per CPU in one RT cgroup keep switching between different
    CPU masks (single CPUs, pairs, all) for 20 s, and sleep now and then. RT
    placement must pick a CPU from each task's own mask. When it used one mask
    per cgroup, copied from whichever task of the cgroup ran last, the kernel
    ejected the scheduler ("SCX_DSQ_LOCAL[_ON] target CPU not allowed")."""
    if nproc() < 2:
        skip("needs at least 2 CPUs")
    dur = 20
    procs = Procs()
    try:
        procs.start(layout.hw, affinity_hopper(dur), 2 * nproc(), stdout=subprocess.PIPE)
        changes = [int(p.communicate(timeout=dur + 60)[0] or 0) for p in procs.procs]
    finally:
        procs.stop()
    record_property("mask_changes", sum(changes))
    scheduler.assert_healthy()
    assert min(changes) > 0, f"a process never changed its mask: {changes}"


@pytest.mark.quick
def test_stress_ng_in_rt(scheduler, layout, artifacts):
    """The same with stress-ng in the RT tier only, for 20 s: CPU and fork
    workers, and one worker that changes its own affinity as fast as it can.
    With one mask per cgroup, the kernel ejected the scheduler in 5 of 6 runs.
    It also left hundreds of RT counts per CPU behind, which the counter
    check after the test catches."""
    require("stress-ng")
    if nproc() < 2:
        skip("needs at least 2 CPUs")
    p = stress_ng(layout.hw, 20)
    out, _ = p.communicate(timeout=120)
    (artifacts / "stress-ng.log").write_bytes(out)
    scheduler.assert_healthy()


@pytest.mark.quick
def test_lone_bk_task_gets_a_cpu(scheduler, layout, record_property):
    """A CPU-bound BK task alone on an idle machine gets a whole CPU. Unfixed,
    its CPU went idle at every slice end (SCX_ENQ_LAST, no kick) and the task
    waited for an unrelated wakeup: about 0.4 of a CPU."""
    with busy_loops(layout.bk, 1):
        time.sleep(1)
        w = Window(layout.bk)
        time.sleep(5)
        (bk,) = w.stop()
    share = bk / w.elapsed
    record_property("bk_share", round(share, 3))
    assert share >= (0.85 if limits.VM else 0.95), f"a lone BK task got {share:.2f} of a CPU"
