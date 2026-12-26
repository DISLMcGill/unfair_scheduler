"""The lock-holder boost of a LOCK_HINTING=1 build, without PostgreSQL: the test
writes the lock wait to the scheduler's ring buffer, as the patched server does."""

import ctypes
import ctypes.util
import os
import time

import pytest

from ufs.load import Procs, busy, busy_loops, nproc
from ufs.stats import assigned_cpu

POSTGRES_RB_PATH = "/sys/fs/bpf/postgres_rb"


class WaitEvent(ctypes.Structure):
    """struct pg_wait_event in scx_weightedcg.bpf.c"""
    _fields_ = [("lock", ctypes.c_uint64), ("pid", ctypes.c_int32), ("owner_pid", ctypes.c_int32),
                ("event_info", ctypes.c_uint32), ("is_start", ctypes.c_uint8),
                ("is_acquire_event", ctypes.c_uint8), ("type", ctypes.c_uint8), ("pad", ctypes.c_uint8)]


def report_wait(waiter, holder, start=True):
    bpf = ctypes.CDLL(os.environ.get("LIBBPF_SO") or ctypes.util.find_library("bpf") or "libbpf.so.1", use_errno=True)
    bpf.user_ring_buffer__new.restype = bpf.user_ring_buffer__reserve.restype = ctypes.c_void_p
    fd = bpf.bpf_obj_get(POSTGRES_RB_PATH.encode())
    assert fd >= 0, os.strerror(ctypes.get_errno())
    rb = ctypes.c_void_p(bpf.user_ring_buffer__new(fd, None))
    assert rb, os.strerror(ctypes.get_errno())
    sample = ctypes.c_void_p(bpf.user_ring_buffer__reserve(rb, ctypes.c_uint32(ctypes.sizeof(WaitEvent))))
    assert sample, os.strerror(ctypes.get_errno())
    ctypes.memmove(sample, ctypes.byref(WaitEvent(lock=1, pid=waiter, owner_pid=holder, is_start=start)),
                   ctypes.sizeof(WaitEvent))
    bpf.user_ring_buffer__submit(rb, sample)
    bpf.user_ring_buffer__free(rb)
    os.close(fd)


def cpu_s(pid):
    with open(f"/proc/{pid}/schedstat") as f:
        return int(f.read().split()[0]) / 1e9


def test_long_boost_does_not_starve_sens(scheduler, layout, record_property):
    """Time-sensitive loops use every CPU and the background holder stays boosted for seconds. It
    keeps its CPU, and the time-sensitive loop that ran there must share the others."""
    if not os.path.exists(POSTGRES_RB_PATH):
        pytest.skip("needs a build with LOCK_HINTING=1")
    tasks = Procs()
    try:
        (holder,) = tasks.start(layout.bg, busy(30))
        (waiter,) = tasks.start(layout.hw, ["sleep", "60"])
        with busy_loops(layout.hw, nproc(), busy(30)) as loops:
            time.sleep(1)
            report_wait(waiter.pid, holder.pid)
            time.sleep(0.5)
            pids = [holder.pid, *loops.pids]
            before = [cpu_s(p) for p in pids]
            time.sleep(6)
            held, *shares = [(cpu_s(p) - b) / 6 for p, b in zip(pids, before)]
    finally:
        tasks.stop()
    record_property("holder_cpu_share", round(held, 2))
    record_property("loop_cpu_shares", [round(x, 2) for x in shares])
    assert held > 0.8, f"the boosted holder got {held:.0%} of a CPU"
    assert min(shares) > 0.2, f"a time-sensitive loop starved next to the boosted holder: {shares}"
    scheduler.assert_healthy()


def test_boost_lasts_until_the_last_waiter_is_done(scheduler, layout, record_property):
    """Two time-sensitive tasks wait for the same background holder, and one of them gives up. The
    holder stays boosted for the other one, and starves again when nobody waits."""
    if not os.path.exists(POSTGRES_RB_PATH):
        pytest.skip("needs a build with LOCK_HINTING=1")
    tasks = Procs()

    def share(seconds=2):
        time.sleep(0.5)
        before = cpu_s(holder.pid)
        time.sleep(seconds)
        return round((cpu_s(holder.pid) - before) / seconds, 2)

    try:
        (holder,) = tasks.start(layout.bg, busy(30))
        first, second = tasks.start(layout.hw, ["sleep", "60"], n=2)
        with busy_loops(layout.hw, nproc(), busy(30)):
            time.sleep(1)
            report_wait(first.pid, holder.pid)
            report_wait(second.pid, holder.pid)
            both = share()
            report_wait(first.pid, holder.pid, start=False)
            one = share()
            report_wait(second.pid, holder.pid, start=False)
            none = share()
            assigned = [assigned_cpu(p.pid) for p in (first, holder)]
    finally:
        tasks.stop()
    record_property("holder_cpu_shares", [both, one, none])
    assert both > 0.8, f"the boosted holder got {both:.0%} of a CPU"
    assert one > 0.8, f"the holder lost its boost with one waiter left: {one:.0%} of a CPU"
    assert none < 0.1, f"the holder kept its boost with no waiter left: {none:.0%} of a CPU"
    assert assigned[0] is not None
    assert assigned[1] is None, "the holder keeps a CPU assigned after its boost"
    scheduler.assert_healthy()
