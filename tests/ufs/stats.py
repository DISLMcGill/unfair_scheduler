"""The scheduler's counters, read straight from its BPF maps with bpftool.

Unlike the loader's output, this works at any moment, and the counters are
cumulative since the scheduler was loaded.
"""

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from . import REPO
from .measure import parse_stat

BPFTOOL = os.environ.get("BPFTOOL", "bpftool")
# Program names of the scheduler's struct_ops callbacks (truncated to 15 chars
# by the kernel). Only one sched_ext scheduler can be loaded at a time.
OPS_PROGS = {"select_cpu", "enqueue", "dispatch", "running", "stopping", "runnable",
             "quiescent", "init_task", "exit_task", "cgroup_init", "cgroup_move", "ufs_exit"}


def stat_indices(header: Path = None) -> dict:
    """{"STAT_ACT": 0, ...} from enum stat_idx in scx_weightedcg.h."""
    text = Path(header or REPO / "scx_weightedcg.h").read_text()
    body = re.search(r"enum stat_idx \{(.*?)\};", text, re.S).group(1)
    body = re.sub(r"/\*.*?\*/|//[^\n]*", "", body, flags=re.S)
    names = re.findall(r"\b(STAT_[A-Z0-9_]+)\b", body)
    return {n: i for i, n in enumerate(names) if n != "STAT_NR"}


def _val(v):
    """bpftool prints a value as a number (with BTF) or as a list of hex bytes."""
    if isinstance(v, int):
        return v
    return int.from_bytes(bytes(int(x, 16) for x in v), "little")


def sum_percpu_dump(entries) -> dict:
    """{index: sum over CPUs} from 'bpftool -j map dump' of a per-CPU array."""
    out = {}
    for e in entries:
        e = e.get("formatted", e)
        out[_val(e["key"])] = sum(_val(v["value"]) for v in e["values"])
    return out


def _bpftool(*args):
    # a file, not a pipe: the first 4 KB would wake the driver, and the rest of the dump would count it
    with tempfile.TemporaryFile("w+") as out:
        subprocess.run([BPFTOOL, "-j", *args], check=True, stdout=out, stderr=subprocess.PIPE, text=True)
        out.seek(0)
        return json.load(out)


def find_map(name: str) -> int:
    """The id of the scheduler's map NAME: one used by a struct_ops program of
    the scheduler, else the newest map of that name."""
    ours = set()
    for prog in _bpftool("prog", "show"):
        if prog.get("type") == "struct_ops" and prog.get("name") in OPS_PROGS:
            ours.update(prog.get("map_ids", []))
    maps = [m["id"] for m in _bpftool("map", "show") if m.get("name") == name]
    mine = [i for i in maps if i in ours]
    if not (mine or maps):
        raise RuntimeError(f"BPF map {name!r} not found: is the scheduler loaded?")
    return max(mine or maps)


class Stats:
    def __init__(self, header: Path = None):
        self.idx = stat_indices(header)

    def read(self) -> dict:
        """{"STAT_DIRECT_SENS": 12, ...}"""
        tot = sum_percpu_dump(_bpftool("map", "dump", "id", str(find_map("stats"))))
        return {n: tot.get(i, 0) for n, i in self.idx.items()}

    @staticmethod
    def delta(before: dict, after: dict) -> dict:
        return {k: after.get(k, 0) - before.get(k, 0) for k in after}


def cpu_counters(ncpus: int) -> list:
    """The per-CPU task counters of the scheduler (struct cpu_ctx), one dict
    per CPU, e.g. [{"sens_cnt": 0, "bg_cnt": 1, "bg_cnt_pending": 0, ...}].
    sens_cnt counts the time-sensitive tasks queued for or running on that CPU; while it is
    not 0, the CPU counts as a time-sensitive CPU and dispatches no background task."""
    rows = {}
    for e in _bpftool("map", "dump", "id", str(find_map("cpu_ctx"))):
        e = e.get("formatted", e)
        rows[_val(e["key"])] = e["value"]
    return [rows[i] for i in range(ncpus)]


def assigned_cpu(pid: int):
    """The CPU that the scheduler assigned to the time-sensitive task PID, or None"""
    for e in _bpftool("map", "dump", "id", str(find_map("sens_task_assignments"[:15]))):
        e = e.get("formatted", e)
        if _val(e["key"]) == pid:
            return _val(e["value"]["cpu"])
    return None


# the per-CPU counters that must be at rest when no task of the test is left;
# pi_boost_cnt exists only in LOCK_HINTING builds
COUNTERS = ("sens_cnt", "bg_cnt", "bg_cnt_pending", "pi_boost_cnt")


def counter_leak(ncpus: int, reads: int = 10, interval: float = 0.1,
                 sens_allowed: int = 1, bg_allowed: int = 0):
    """None if the per-CPU task counters are back at rest, else the last
    reading. At rest, no CPU is reserved for a boosted lock holder
    (pi_boost_cnt), and at most SENS_ALLOWED time-sensitive tasks and BG_ALLOWED background tasks
    (running or holding a pending slot) are counted: bpftool reads the map as
    a running task of the driver's tier, so the driver allows one count in its
    own tier (default: time-sensitive driver). BG_ALLOWED None ignores the background counts, for
    a check while background tasks run. Tasks that run for a moment make single
    readings noisy; a leaked count stays, so one clean reading out of READS is
    enough."""
    last = None
    for i in range(reads):
        rows = cpu_counters(ncpus)
        last = {k: [_val(r.get(k, 0)) for r in rows] for k in COUNTERS}
        if (sum(last["sens_cnt"]) <= sens_allowed and sum(last["pi_boost_cnt"]) == 0
                and (bg_allowed is None
                     or sum(last["bg_cnt"]) + sum(last["bg_cnt_pending"]) <= bg_allowed)):
            return None
        if i + 1 < reads:
            time.sleep(interval)
    return last


def driver_counter_leak(ncpus: int, sens_cg, bg_cg, check_bg: bool = True):
    """counter_leak() as seen from a test driver in SENS_CG: the driver and its
    bpftool are time-sensitive tasks there and may both be counted. If the counters are
    not at rest, read again with the driver in BG_CG, where no time-sensitive count may be
    left and bpftool is the one background task allowed. Not if every CPU counts a time-sensitive
    task: no CPU would run the driver as a background task again.

    Returns (leak, first): LEAK is None if the counters are at rest (from the
    first or the second reading), else the second reading with the first one
    and the runnable threads added; FIRST is the first reading if a second one
    was needed, else None. CHECK_BG False checks only the time-sensitive counts, for a
    check while background tasks run."""
    first = counter_leak(ncpus, bg_allowed=0 if check_bg else None)
    if first is None:
        return None, None
    first["runnable (pid, cpu, comm)"] = runnable_tasks()
    if min(first["sens_cnt"]) > 0:
        return first, first
    bg_cg.add(os.getpid())
    try:
        time.sleep(0.2)  # the move takes effect once the driver sleeps (self-demotion)
        again = counter_leak(ncpus, reads=5, sens_allowed=0, bg_allowed=1 if check_bg else None)
    finally:
        sens_cg.add(os.getpid())
    if again is not None:
        again["first reading (driver time-sensitive)"] = {k: first[k] for k in COUNTERS}
        again["runnable (pid, cpu, comm)"] = first["runnable (pid, cpu, comm)"]
    return again, first


def runnable_tasks() -> list:
    """(pid, cpu, comm) of every thread in state R, from /proc, to tell a
    leaked count from a time-sensitive task that really is queued or running."""
    out = []
    for task in Path("/proc").glob("[0-9]*/task/[0-9]*/stat"):
        try:
            comm, fields = parse_stat(task.read_text())
        except (OSError, ValueError, IndexError):
            continue
        if fields[0] == "R":
            out.append((int(task.parent.name), int(fields[36]), comm))
    return out
