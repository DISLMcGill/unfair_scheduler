"""Regression tests for fixed scheduler bugs: each test failed (most by
ejecting the scheduler) before its fix."""

import ctypes
import os
import platform
import signal
import subprocess
import tempfile
import threading
import time

import pytest

from ufs import limits, skip
from ufs.load import BUSY, Procs, affinity_hopper, busy, busy_loops, nproc, require, stress_ng
from ufs.measure import SchedStat, Window, cpu_over, delta, last_cpu, snapshot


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


@pytest.mark.quick
@pytest.mark.parametrize("load", ["idle", "busy", "starved"])
def test_cpu_controller_toggle(scheduler, layout, load):
    """The cpu controller of a living cgroup is switched off and on again, as
    systemd does for the slices of a user who logs in. This ejected the
    scheduler ("unexpected !NULL cgv_node stash")."""
    top = layout.child("toggle")
    cg = top.child("bg")
    control = top.path / "cgroup.subtree_control"
    procs, sens = Procs(), Procs()
    try:
        procs.start(cg, ["true"] if load == "idle" else BUSY, 2 * nproc())
        if load == "idle":
            for p in procs.procs:
                p.wait()
        if load == "starved":
            sens.start(layout.hw, BUSY, nproc())
        for i in range(50):
            for state in ("-cpu", "+cpu"):
                control.write_text(state)
                time.sleep(0.01)
                scheduler.assert_healthy(f"{state}, round {i + 1}")
        sens.stop()
        if load != "idle":
            before = cg.usage_usec()
            time.sleep(1)
            used = (cg.usage_usec() - before) / 1e6
            assert used > 0.5 * nproc(), f"the cgroup got {used:.2f} CPU-s in 1 s"
        scheduler.assert_healthy()
    finally:
        sens.stop()
        procs.stop()
        top.remove()


# membarrier(MEMBARRIER_CMD_GLOBAL) returns only after an RCU grace period (synchronize_rcu()).
# A grace period ends only when the RCU kthreads have run, so the time of the call shows whether
# kernel threads get CPU time under time-sensitive saturation.
SYS_MEMBARRIER = {"x86_64": 324, "aarch64": 283}
MEMBARRIER_CMD_QUERY, MEMBARRIER_CMD_GLOBAL = 0, 1


def grace_period_starter():
    """A function that starts a wait for a grace period and returns the event of its end"""
    nr = SYS_MEMBARRIER.get(platform.machine())
    if nr is None:
        skip(f"no membarrier syscall number for {platform.machine()}")
    libc = ctypes.CDLL(None, use_errno=True)
    cmds = libc.syscall(nr, MEMBARRIER_CMD_QUERY, 0, 0)
    if cmds < 0 or not cmds & MEMBARRIER_CMD_GLOBAL:
        skip("membarrier(MEMBARRIER_CMD_GLOBAL) not available (nohz_full?)")

    def start():
        done = threading.Event()

        def wait():
            libc.syscall(nr, MEMBARRIER_CMD_GLOBAL, 0, 0)
            done.set()

        # a thread: synchronize_rcu() cannot be interrupted, and returns once the loops stop
        threading.Thread(target=wait, daemon=True).start()
        return done

    return start


@pytest.mark.quick
def test_kthreads_run_under_sens_saturation(scheduler, layout, record_property):
    """An RCU grace period, which needs the RCU kthreads, ends while time-sensitive busy
    loops saturate every CPU. With kernel threads in the background tier, it waited for
    the end of the saturation; after 21 s RCU reported a stall."""
    start_grace_period = grace_period_starter()
    with busy_loops(layout.hw, nproc()):
        time.sleep(0.5)
        t0 = time.monotonic()
        ok = start_grace_period().wait(limits.KTHREAD_WAIT_S)
        waited = time.monotonic() - t0
    record_property("grace_period_s", round(waited, 3))
    assert ok, f"no RCU grace period in {waited:.1f}s of time-sensitive saturation: kernel threads starve"


# The kernel looks up a path inside one RCU read-side section. /dev is in memory; the root file system of a
# VM is not, and the lookup would sleep.
STAT = "import os\nos.chdir('/dev')\nwhile True: os.stat('./' * 2000)"


@pytest.mark.quick
def test_starved_task_leaves_its_rcu_section(scheduler, layout, record_property):
    """Background tasks are preempted inside an RCU read-side section and starve. They must get the
    time to leave it: after 21 s without a grace period, the kernel ejected the scheduler."""
    start_grace_period = grace_period_starter()
    bg = Procs()
    try:
        bg.start(layout.bg, ["python3", "-c", STAT], 4 * nproc())
        bg.wait_busy()
        with busy_loops(layout.hw, nproc()):
            t0 = time.monotonic()
            ok = start_grace_period().wait(20)
            waited = time.monotonic() - t0
            scheduler.assert_healthy()
        record_property("grace_period_s", round(waited, 3))
        assert ok, f"no RCU grace period in {waited:.1f}s"
    finally:
        bg.stop()


APPEND = """
import os, sys, time
with open(sys.argv[1], "wb", buffering=0) as f:
    end = time.monotonic() + 5
    while time.monotonic() < end:
        f.write(b"x" * 1000)
        os.fsync(f.fileno())
"""


@pytest.mark.quick
def test_interrupted_kthread_goes_first(scheduler, layout, record_property):
    """Time-sensitive tasks append to files and sync them, next to a busy loop per CPU. The journal
    thread of the file system wakes another kernel thread for each disk request, which interrupts
    it. It must not wait behind the busy loops then."""
    journals = [int(p) for p in subprocess.run(["pgrep", "^jbd2/"], stdout=subprocess.PIPE).stdout.split()]
    if not journals:
        pytest.skip("no file system with a journal thread (ext4)")  # also in the CI: its VMs have no disk
    writers = Procs()
    with tempfile.TemporaryDirectory(dir="/var/tmp") as tmp, busy_loops(layout.hw, nproc()):
        time.sleep(0.5)
        before = snapshot(journals)
        try:
            for i in range(3):
                writers.start(layout.hw, ["python3", "-c", APPEND, f"{tmp}/{i}"])
            for p in writers.procs:
                p.wait(timeout=30)
        finally:
            writers.stop()
        ran = delta(before, snapshot(journals)).values()
        scheduler.assert_healthy()
    slices, waited = sum(s.slices for s in ran), sum(s.wait_ns for s in ran)
    if slices < 100:
        pytest.skip("/var/tmp is not on a file system with a journal thread")
    ms = waited / slices / 1e6
    record_property("wait_ms", round(ms, 3))
    assert ms < 0.5, f"the journal thread waited {ms:.1f} ms for a CPU each time"


@pytest.mark.long
def test_sens_saturation_beyond_watchdog(scheduler, layout):
    """Time-sensitive busy loops on every CPU for longer than the kernel's 30 s limit.
    Kernel threads (sched_ext watchdog worker, RCU) must keep running, and
    starved background tasks must be touched in time."""
    with busy_loops(layout.hw, nproc()):
        end = time.monotonic() + limits.SATURATION_S
        while time.monotonic() < end:
            time.sleep(1)
            scheduler.assert_healthy("during time-sensitive saturation")


@pytest.mark.long
def test_starvation_guard(scheduler, layout, record_property):
    """Time-sensitive busy loops saturate all CPUs for UFS_GUARD_DUR_S (default 120 s),
    far beyond the kernel's 30 s limit. The scheduler is not ejected, and a
    starved background busy loop is touched but gets no real CPU time."""
    dur = limits.GUARD_DUR_S
    bg_loop, sens = Procs(), Procs()
    try:
        bg_loop.start(layout.bg, BUSY)
        bg_loop.wait_in(layout.bg)
        pid = bg_loop.pids[0]
        guard0 = scheduler.counters()["STARVE"]

        sens.start(layout.hw, busy(dur + 300), nproc())
        t_start = time.monotonic()
        time.sleep(1)
        before = SchedStat.of(pid)
        while time.monotonic() - t_start < dur:
            time.sleep(1)
            scheduler.assert_healthy(f"{time.monotonic() - t_start:.0f}s into the saturation")
        after = SchedStat.of(pid)
        guard1 = scheduler.counters()["STARVE"]
        sens.stop()

        touches = guard1["touch"] - guard0["touch"]
        record_property("touches", touches)
        d = after - before
        record_property("background loop during saturation", str(d))
        assert d.cpu_ns / 1000 < limits.STARVED_CPU_US, f"the background loop ran during time-sensitive saturation: {d}"
        assert touches > 0, "the starvation guard touched no task"
    finally:
        sens.stop()
        bg_loop.stop()


@pytest.mark.long
def test_loader_reports_under_saturation(scheduler, layout):
    """The loader is time-sensitive, so its statistics keep coming under time-sensitive
    saturation."""
    dur = 20
    with busy_loops(layout.hw, nproc()):
        t0 = time.monotonic()
        time.sleep(dur)
        blocks = scheduler.out.seq_times(since=t0)
    expected = dur / 2  # one block every 2 s
    assert len(blocks) >= limits.LOADER_BLOCKS * expected, f"{len(blocks)} statistics blocks in {dur}s"


@pytest.mark.quick
def test_mixed_masks_in_one_sens_cgroup(scheduler, layout, record_property):
    """Two processes per CPU in one time-sensitive cgroup keep switching between different
    CPU masks (single CPUs, pairs, all) for 20 s, and sleep now and then. time-sensitive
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
def test_stress_ng_in_sens(scheduler, layout, artifacts):
    """The same with stress-ng in the time-sensitive tier only, for 20 s: CPU and fork
    workers, and one worker that changes its own affinity as fast as it can.
    With one mask per cgroup, the kernel ejected the scheduler in 5 of 6 runs.
    It also left hundreds of time-sensitive counts per CPU behind, which the counter
    check after the test catches."""
    require("stress-ng")
    if nproc() < 2:
        skip("needs at least 2 CPUs")
    p = stress_ng(layout.hw, 20)
    out, _ = p.communicate(timeout=120)
    (artifacts / "stress-ng.log").write_bytes(out)
    scheduler.assert_healthy()


@pytest.mark.quick
def test_lone_bg_task_gets_a_cpu(scheduler, layout, record_property):
    """A CPU-bound background task alone on an idle machine gets a whole CPU. Unfixed,
    its CPU went idle at every slice end (SCX_ENQ_LAST, no kick) and the task
    waited for an unrelated wakeup: about 0.4 of a CPU."""
    with busy_loops(layout.bg, 1):
        time.sleep(1)
        w = Window(layout.bg)
        time.sleep(5)
        (bg,) = w.stop()
    share = bg / w.elapsed
    record_property("bg_share", round(share, 3))
    assert share >= (0.85 if limits.VM else 0.95), f"a lone background task got {share:.2f} of a CPU"


@pytest.mark.quick
def test_sens_loops_cover_all_cpus(scheduler, layout, record_property):
    """One time-sensitive busy loop per CPU, started and stopped in 8 rounds next to one
    Background busy loop per CPU: in every round, each CPU must get a time-sensitive loop, so
    background gets no CPU. time-sensitive tasks are assigned to the CPU with the fewest
    assigned time-sensitive tasks, sleeping ones included, so two loops can get the same
    CPU."""
    rounds = []
    with busy_loops(layout.bg, nproc()):
        for _ in range(8):
            with busy_loops(layout.hw, nproc()) as sens:
                sens.wait_busy()
                time.sleep(0.5)
                w = Window(layout.bg, layout.hw)
                time.sleep(1.5)
                bg_s, _ = w.stop()
                rounds.append((round(bg_s / w.elapsed, 3), sorted(last_cpu(p) for p in sens.pids)))
        scheduler.assert_healthy()
    record_property("bg_cpus_and_sens_loop_cpus", rounds)
    bad = [r for r in rounds if r[0] > 0.1]
    assert not bad, f"{len(bad)} of {len(rounds)} rounds left CPU time to background under time-sensitive saturation: {bad}"


SHORT_SENS = "import time\nwhile True:\n time.sleep(0.005)\n t = time.perf_counter()\n while time.perf_counter() - t < 0.0005: pass"


@pytest.mark.quick
def test_moved_sens_loop_does_not_let_bg_run(scheduler, layout, record_property):
    """One time-sensitive busy loop per CPU, started and stopped in 8 rounds, next to time-sensitive
    tasks that wake all the time. If two loops were assigned to one CPU, one
    moves. Background must not run where it was preempted, nor where it left."""
    rounds = []
    with busy_loops(layout.bg, 1) as bg, busy_loops(layout.hw, 3, ["python3", "-c", SHORT_SENS]):
        for _ in range(8):
            with busy_loops(layout.hw, nproc()) as sens:
                sens.wait_busy()
                time.sleep(0.5)
                before = SchedStat.of(bg.pids[0])
                time.sleep(1.5)
                rounds.append(round((SchedStat.of(bg.pids[0]) - before).cpu_ns / 1e6, 1))
        scheduler.assert_healthy()
    record_property("bg_ms_per_round", rounds)
    # a kernel task that takes a CPU for a moment can send a loop behind another one: background then runs for a while
    late = [ms for ms in rounds if ms >= 30]
    assert len(late) <= 1 and max(rounds) < 200, f"the background loop ran during time-sensitive saturation, ms per 1.5 s round: {rounds}"


LOCKING_SENS = """
import fcntl, random, sys, time
end = time.perf_counter() + float(sys.argv[1])
locks = [open(f, "w") for f in sys.argv[2:]]
def spin(s):
    t = time.perf_counter() + s
    while time.perf_counter() < t:
        pass
worst = 0
while time.perf_counter() < end:
    t = time.perf_counter()
    spin(0.0001)
    f = random.choice(locks)
    fcntl.flock(f, fcntl.LOCK_EX)
    spin(0.0003)
    fcntl.flock(f, fcntl.LOCK_UN)
    time.sleep(0.00002)
    worst = max(worst, time.perf_counter() - t)
print(worst)
"""


@pytest.mark.quick
def test_no_cpu_sleeps_with_a_queued_sens_task(scheduler, layout, record_property, tmp_path):
    """Short time-sensitive tasks of two weights, twice as many as CPUs, share 4 locks. If
    a preempted task leaves a CPU that dispatch() gave back to it, that CPU
    sleeps with a time-sensitive task in its queue, and the others wait for its lock."""
    files = [str(tmp_path / f"lock{i}") for i in range(4)]
    sens = Procs()
    try:
        with busy_loops(layout.bg, nproc()):
            for name, weight in (("hw_a", 100), ("hw_b", 67)):
                sens.start(layout.child(name, weight=weight), ["python3", "-c", LOCKING_SENS, "15", *files], nproc(),
                         stdout=subprocess.PIPE, text=True)
            worst = max(float(p.communicate(timeout=60)[0]) for p in sens.procs)
        scheduler.assert_healthy()
    finally:
        sens.stop()
    record_property("longest_round_ms", round(1000 * worst))
    assert worst < 0.1, f"a time-sensitive task waited {worst:.2f} s"


BURSTY_WAKER = """
import os, time
while True:
    end = time.perf_counter() + 0.002
    while time.perf_counter() < end:
        pass
    os.write(1, b"x")
    time.sleep(0.001)
"""
CLIENT = """
import os
while os.read(0, 1):
    pass
"""


@pytest.mark.quick
def test_bg_client_does_not_slow_an_sens_task(scheduler, layout, record_property):
    """A time-sensitive task shares a CPU with a time-sensitive busy loop of another cgroup. It
    wakes a background client on another CPU right before it sleeps, as a database backend
    does. The client's cgroup must not change the time-sensitive task's share."""
    if nproc() < 2:
        skip("needs 2 CPUs")
    waker = layout.child("hw_waker", weight=100, cpus="1")
    loop = layout.child("hw_loop", weight=100, cpus="1")
    client = layout.child("client", weight=10000, cpus="0")
    share = {}
    with busy_loops(loop, 1):
        for reader in ("none", "background"):
            r, w = os.pipe()
            procs = Procs()
            try:
                if reader == "background":
                    procs.start(client, ["python3", "-c", CLIENT], stdin=r)
                    out = w
                else:
                    out = subprocess.DEVNULL
                procs.start(waker, ["python3", "-c", BURSTY_WAKER], stdout=out)
                time.sleep(1)
                win = Window(waker, loop)
                time.sleep(5)
                a, b = win.stop()
                share[reader] = round(a / (a + b), 3)
            finally:
                procs.stop()
                os.close(r)
                os.close(w)
        scheduler.assert_healthy()
    record_property("sens_task_share", share)
    assert share["background"] > 0.8 * share["none"], f"the background client changed the time-sensitive task's share: {share}"


@pytest.mark.quick
def test_bg_tasks_use_all_cpus(scheduler, layout, record_property):
    """One busy loop per CPU in one background cgroup, no time-sensitive load. A CPU that looked for
    work while another CPU had the cgroup off the tree went idle for good."""
    with busy_loops(layout.bg, nproc()):
        time.sleep(1)
        w = Window(layout.bg)
        time.sleep(5)
        (bg,) = w.stop()
    share = bg / (nproc() * w.elapsed)
    record_property("bg_share", round(share, 3))
    assert share > 0.9, f"the background tasks got {share:.0%} of the CPUs"


@pytest.mark.quick
def test_moved_sens_task_does_not_wait_for_its_turn(scheduler, layout, record_property):
    """A sleeping time-sensitive task moves to a time-sensitive cgroup that has used much CPU time on
    another CPU. It must share its CPU with the busy loop there right after it wakes up."""
    cpus = sorted(os.sched_getaffinity(0))[-2:]
    if len(cpus) < 2:
        skip("needs two CPUs")
    pinned = lambda cpu: ["taskset", "-c", str(cpu), *BUSY]
    other = layout.child("hw_other")
    try:
        with busy_loops(layout.hw, 1, pinned(cpus[1])):
            time.sleep(3)
            with busy_loops(layout.hw, 1, pinned(cpus[0])), busy_loops(other, 1, pinned(cpus[0])) as moved:
                time.sleep(0.5)
                pid = moved.pids[0]
                os.kill(pid, signal.SIGSTOP)
                time.sleep(0.2)
                layout.hw.add(pid)
                before = SchedStat.of(pid)
                os.kill(pid, signal.SIGCONT)
                time.sleep(0.6)
                ran = (SchedStat.of(pid) - before).cpu_ns / 1e6
        scheduler.assert_healthy()
    finally:
        other.remove()
    record_property("ms_in_600_ms", round(ran))
    assert ran > 150, f"the moved task ran for {ran:.0f} ms of the first 600 ms, next to one busy loop"


# a busy loop that blocks for a moment now and then, as on a page fault
BLOCKING_LOOP = """
import time
while True:
    end = time.perf_counter() + 0.06
    while time.perf_counter() < end: pass
    time.sleep(0.001)
"""


@pytest.mark.quick
def test_woken_sens_task_returns_to_its_free_cpu(scheduler, layout, record_property):
    """One time-sensitive loop per CPU, but two of them are assigned to one CPU, because sleeping
    tasks are assigned to another. The loops spread, and stay spread after they block."""
    last = sorted(os.sched_getaffinity(0))[-1]
    if nproc() < 2:
        skip("needs two CPUs")
    with busy_loops(layout.bg, nproc()), \
            busy_loops(layout.hw, 4, ["taskset", "-c", str(last), "sleep", "1000"]):
        time.sleep(0.3)
        with busy_loops(layout.hw, nproc(), ["python3", "-c", BLOCKING_LOOP]):
            time.sleep(1)
            w = Window(layout.bg)
            time.sleep(4)
            (bg,) = w.stop()
        scheduler.assert_healthy()
    share = bg / w.elapsed
    record_property("bg_cpus", round(share, 3))
    assert share < 0.25, f"background got {share:.2f} CPUs next to one time-sensitive loop per CPU"


@pytest.mark.quick
def test_changes_of_running_sens_tasks(scheduler, layout, record_property):
    """One time-sensitive loop per CPU, and the driver keeps changing their nice values. The kernel
    reports this on the driver's CPU; background tasks still get no CPU time."""
    with busy_loops(layout.bg, nproc()), busy_loops(layout.hw, nproc()) as loops:
        time.sleep(1)
        w = Window(layout.bg)
        for i in range(800):
            for pid in loops.pids:
                os.setpriority(os.PRIO_PROCESS, pid, i % 2)
            time.sleep(0.005)
        (bg,) = w.stop()
        scheduler.assert_healthy()
    share = bg / w.elapsed
    record_property("bg_cpus", round(share, 3))
    assert share < 0.05, f"background got {share:.2f} CPUs next to one time-sensitive loop per CPU"


@pytest.mark.quick
@pytest.mark.skipif(not os.path.exists("/sys/kernel/debug/sched/ext_server"), reason="this kernel has no ext_server")
@pytest.mark.parametrize("tier", [pytest.param("hw", id="time-sensitive"), pytest.param("bg", id="background")])
def test_pinned_task_next_to_fifo_hog(scheduler, layout, tier, record_property):
    """A busy loop that may only run on a CPU with an endless SCHED_FIFO task: it gets what the
    kernel reserves for sched_ext tasks there, 50 ms per second."""
    hog, cpu = Procs(), str(nproc() - 1)
    with busy_loops(getattr(layout, tier), 1, ["taskset", "-c", cpu, *BUSY]) as loop:
        (pid,) = loop.pids
        time.sleep(1)
        try:
            hog.start(layout.hw, ["chrt", "-f", "50", "taskset", "-c", cpu, *busy(7)])
            time.sleep(0.5)
            used, _ = cpu_over([pid], 5)
        finally:
            hog.stop()
        scheduler.assert_healthy()
    record_property("loop_cpu_ms", round(used[pid] * 1000))
    assert used[pid] >= 0.1, f"the loop got {used[pid] * 1000:.0f} ms of CPU in 5 s next to a SCHED_FIFO task"


# sleeps and wakes as often as it can
FIFO_WAKES = """
import sys, time
end = time.monotonic() + float(sys.argv[1])
n = 0
while time.monotonic() < end:
    time.sleep(0.0001)
    n += 1
print(n)
"""


@pytest.mark.quick
def test_many_short_fifo_runs(scheduler, layout, record_property):
    """A SCHED_FIFO task runs thousands of times per second on a CPU where many time-sensitive
    loops wait for their turn, like a busy interrupt thread. The kernel removes a scheduler that
    places a task again 256 times before it runs."""
    fifo, cpu = Procs(), str(nproc() - 1)
    with busy_loops(layout.hw, 16, ["taskset", "-c", cpu, *BUSY]):
        time.sleep(1)
        try:
            p = fifo.start(layout.hw, ["chrt", "-f", "50", "taskset", "-c", cpu, "python3", "-c", FIFO_WAKES, "8"], 1,
                           stdout=subprocess.PIPE, text=True)[0]
            runs = int(p.communicate(timeout=30)[0])
        finally:
            fifo.stop()
        scheduler.assert_healthy()
    record_property("fifo_runs_per_s", runs // 8)
