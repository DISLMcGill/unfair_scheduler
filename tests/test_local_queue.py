"""A background task or a kernel thread that select_cpu() put into the local queue of an idle CPU, and a
time-sensitive task that arrives there before it starts."""

import ctypes
import os
import subprocess
import sys
import tempfile
import time

import pytest

from ufs.load import Procs, busy, nproc
from ufs.measure import SchedStat

libc = ctypes.CDLL(None, use_errno=True)
SPIN = "import os, sys; print('ready', flush=True); os.read(int(sys.argv[1]), 8)\nwhile True: pass"
# the kernel collects these numbers with a kernel thread on each CPU
KTHREADS = "import time\nwhile True: open('/proc/sys/vm/stat_refresh').read(); time.sleep(0.004)"


def expire_together(timers, delay_s):
    """In one interrupt of the current CPU, in this order"""
    end = divmod(time.monotonic_ns() + int(delay_s * 1e9), 10**9)
    for fd in timers:
        assert libc.timerfd_settime(fd, 1, (ctypes.c_long * 4)(0, 0, *end), None) == 0


@pytest.mark.quick
def test_bg_leaves_the_queue_of_a_busy_cpu(scheduler, layout, record_property):
    """Kernel threads interrupted the time-sensitive task again and again. It went ahead of the background task
    each time, which was stuck there for up to 10 s, even when another CPU became idle."""
    n = nproc()
    last = n - 1
    timers = [libc.timerfd_create(time.CLOCK_MONOTONIC, 0) for _ in range(2)]
    tasks, loops = Procs(), Procs()

    def spinner(cg, timer, cpu):
        (p,) = tasks.start(cg, ["taskset", "-c", str(cpu), sys.executable, "-c", SPIN, str(timer)],
                           stdout=subprocess.PIPE, pass_fds=timers)
        assert p.stdout.readline() == b"ready\n"
        return p

    def cpu_ms(p):
        return SchedStat.of(p.pid).cpu_ns / 1e6

    waits, ran = [], []
    try:
        for _ in range(4):
            bg = spinner(layout.bg, timers[0], 0)
            hw = spinner(layout.hw, timers[1], last)
            time.sleep(0.05)
            os.sched_setaffinity(bg.pid, range(n))
            for cpu in range(last):
                loops.start(layout.hw, ["taskset", "-c", str(cpu), *busy(120)])
            loops.wait_busy()
            tasks.start(layout.hw, ["taskset", "-c", "0", sys.executable, "-c", KTHREADS])
            os.sched_setaffinity(0, {last})
            expire_together(timers, 0.1)
            os.sched_setaffinity(0, {0})
            before = cpu_ms(bg)
            time.sleep(0.4)
            ran.append(round(cpu_ms(bg) - before, 1))
            assert cpu_ms(hw) > 100
            loops.procs[1].kill()  # CPU 1
            start = time.monotonic()
            before = cpu_ms(bg)
            while cpu_ms(bg) < before + 1 and time.monotonic() < start + 1:
                time.sleep(0.002)
            waits.append(round(time.monotonic() - start, 3))
            os.sched_setaffinity(0, range(n))
            loops.stop()
            tasks.stop()
    finally:
        os.sched_setaffinity(0, range(n))
        loops.stop()
        tasks.stop()
        for fd in timers:
            os.close(fd)
    record_property("bg_ran_ms", ran)
    record_property("wait_s", waits)
    print("bg ran", ran, "ms; waited for the idle CPU", waits, "s")
    assert max(waits) < 0.5, waits
    assert max(ran) < 10, ran  # it is no reason to take the CPU from the time-sensitive task
    scheduler.assert_healthy()


# Syncs a file again and again, which wakes the journal thread
SYNC = """import os, sys, time
f = os.open(sys.argv[1], os.O_WRONLY | os.O_APPEND | os.O_CREAT)
worst = []
end = time.monotonic() + 8
while time.monotonic() < end:
    os.write(f, b"x" * 100)
    t = time.monotonic(); os.fdatasync(f); worst.append(time.monotonic() - t)
print(len(worst), *(round(w * 1000, 1) for w in sorted(worst)[-5:]))
"""
# Wakes up very often. If a journal thread is runnable then, it may be in the queue of this CPU: keep the CPU busy.
OVERTAKE = """import os, sys, time
stats = [os.open(f"/proc/{p}/stat", os.O_RDONLY) for p in sys.argv[1:]]
runnable = lambda: any(b") R " in os.pread(f, 100, 0) for f in stats)
while True:
    time.sleep(.00002)
    t = time.monotonic()
    while runnable() and time.monotonic() < t + .4: pass
"""


@pytest.mark.quick
def test_kthread_leaves_the_queue_of_a_busy_cpu(scheduler, layout, record_property):
    """The same with the journal thread of ext4: a synced write of a time-sensitive task took up to 0.5 s."""
    journals = subprocess.run(["pgrep", "^jbd2/"], stdout=subprocess.PIPE, text=True).stdout.split()
    if not journals:
        pytest.skip("no file system with a journal thread (ext4)")
    last, tasks = nproc() - 1, Procs()
    with tempfile.TemporaryDirectory(dir="/var/tmp") as tmp:
        try:
            for cpu in range(last):
                tasks.start(layout.hw, ["taskset", "-c", str(cpu), *busy(120)])
            tasks.start(layout.hw, ["taskset", "-c", "0", sys.executable, "-c", KTHREADS])
            tasks.start(layout.hw, ["taskset", "-c", str(last), sys.executable, "-c", OVERTAKE, *journals])
            (sync,) = tasks.start(layout.hw, ["taskset", "-c", "0", sys.executable, "-c", SYNC, f"{tmp}/data"],
                                  stdout=subprocess.PIPE)
            syncs, *worst = [float(w) for w in sync.communicate(timeout=60)[0].split()]
        finally:
            tasks.stop()
    record_property("syncs", syncs)
    record_property("worst_ms", worst)
    print(syncs, "synced writes, longest", worst, "ms")
    assert worst[-1] < 200, worst
    scheduler.assert_healthy()
