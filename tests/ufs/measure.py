"""Measurements taken from /proc, without the scheduler's help."""

import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SchedStat:
    """/proc/PID/schedstat: time on the CPU (ns), time waiting (ns), timeslices."""

    cpu_ns: int = 0
    wait_ns: int = 0
    slices: int = 0

    @classmethod
    def of(cls, pid: int) -> "SchedStat":
        try:
            c, w, n = Path(f"/proc/{pid}/schedstat").read_text().split()
            return cls(int(c), int(w), int(n))
        except (FileNotFoundError, ProcessLookupError, ValueError):
            return cls()

    def __sub__(self, other: "SchedStat") -> "SchedStat":
        return SchedStat(self.cpu_ns - other.cpu_ns, self.wait_ns - other.wait_ns, self.slices - other.slices)

    def __str__(self):
        return f"cpu +{self.cpu_ns // 1000} us, timeslices +{self.slices}"


def snapshot(pids):
    return {pid: SchedStat.of(pid) for pid in pids}


def delta(before: dict, after: dict) -> dict:
    return {pid: after[pid] - before[pid] for pid in before if pid in after}


def cpu_over(pids, seconds: float):
    """CPU time of each process over the next SECONDS: ({pid: s}, elapsed s)."""
    t0, before = time.monotonic(), snapshot(pids)
    time.sleep(seconds)
    after, elapsed = snapshot(pids), time.monotonic() - t0
    return {pid: d.cpu_ns / 1e9 for pid, d in delta(before, after).items()}, elapsed


def parse_stat(text: str):
    """(comm, fields) of a /proc/PID/stat line. fields[0] is the state (field 3
    of proc(5)), so field N of proc(5) is fields[N - 3]. comm may contain
    spaces and parentheses; it ends at the last ")"."""
    head, tail = text.rsplit(")", 1)
    return head[head.index("(") + 1:], tail.split()


def read_stat(pid: int, tid: int = None):
    """parse_stat() of /proc/PID/stat (or of thread TID), None if it is gone."""
    path = f"/proc/{pid}/task/{tid}/stat" if tid is not None else f"/proc/{pid}/stat"
    try:
        return parse_stat(Path(path).read_text())
    except (OSError, ValueError, IndexError):
        return None


def proc_state(pid: int) -> str:
    """R, S, D, ... from /proc/PID/stat, or "" if the process is gone."""
    st = read_stat(pid)
    return st[1][0] if st else ""


def last_cpu(pid: int) -> int:
    """The CPU the process last ran on (field 39 of /proc/PID/stat), or -1."""
    st = read_stat(pid)
    return int(st[1][36]) if st else -1


def task_tree_states(pid: int) -> dict:
    """{pid: "state wchan comm"} of a process and its children, for diagnosis."""
    out = {}
    todo = [pid]
    while todo:
        p = todo.pop()
        try:
            wchan = Path(f"/proc/{p}/wchan").read_text()
            kids = Path(f"/proc/{p}/task/{p}/children").read_text().split()
        except OSError:
            continue
        st = read_stat(p)
        if st is None:
            continue
        comm, fields = st
        out[p] = f"{fields[0]} {wchan or '-'} {comm}"
        todo += [int(k) for k in kids]
    return out


def alive(pid: int) -> bool:
    return proc_state(pid) not in ("", "Z", "X")


class Window:
    """CPU time of cgroups over a time window."""

    def __init__(self, *cgroups):
        self.cgroups = cgroups
        self.t0 = time.monotonic()
        self.u0 = [cg.usage_usec() for cg in cgroups]

    def stop(self):
        self.elapsed = time.monotonic() - self.t0
        self.usage = [(cg.usage_usec() - u) / 1e6 for cg, u in zip(self.cgroups, self.u0)]
        return self.usage  # seconds of CPU per cgroup


def voluntary_switches(pid: int) -> int:
    """How often the process gave up the CPU to sleep, or -1 if it is gone."""
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return -1
    return int(status.split("\nvoluntary_ctxt_switches:")[1].split()[0])
