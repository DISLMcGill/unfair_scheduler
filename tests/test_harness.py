"""Unit tests of the harness itself. No root, no sched_ext: run them anywhere."""

import os
import re
import subprocess
import time

import pytest

from ufs import REPO, limits, load, stats
from ufs.cgroups import CG_PARENT, SENS_NAME, is_sens_name
from ufs.measure import SchedStat, alive, last_cpu, parse_stat, proc_state, read_stat, task_tree_states
from ufs.sched import EJECT_RE, parse_blocks
from ufs.stats import stat_indices, sum_percpu_dump

pytestmark = pytest.mark.quick

LOADER_OUTPUT = """slice=20.0ms intv=2.0s dump_cgrps=0 starve_guard=10000ms
[SEQ      3 cpu= 99.8 hweight_gen=17]
RUNNING     act:    12  deact:     3 global:     0 local:   250
CGRP ENQ  cache:   100 update:     2   skip:     0  race:     0
ENQUEUE    skip:     0   race:     0 kworkr:     1  napi:     0  softirq:     2  wq worker:     4  kthread:    77
DISPATCH   keep:     5 expire:     6  empty:     7  gone:     8
PICK NEXT  next:     1  empty:     2 nocgrp:     3  gone:     4     race:     5       fail:     6 aff-fail:     7
BAD      remove:     0
SENS     direct:     9
WQ         hint:     3  reuse:     1
BG    partition:     2
STARVE   guard:   186  touch:   186
LOCK HINT drain:     4 fail:     1 msg:     5 conflict:     0 boost:     3 dispatch:     2
CGRP LAT   name:    hw   sens:     1 weight:   100  enq:     5  dp:     6 dp avg:0.0010  dp max:  0.02 move cnt:     0
"""


def test_parse_loader_blocks():
    (b,) = parse_blocks(LOADER_OUTPUT)
    assert b["seq"] == 3
    assert b["BAD"] == {"remove": 0}
    assert b["LOCK HINT"] == {"drain": 4, "fail": 1, "msg": 5, "conflict": 0, "boost": 3, "dispatch": 2}
    assert b["WQ"] == {"hint": 3, "reuse": 1}
    assert b["BG"] == {"partition": 2}
    assert b["STARVE"] == {"guard": 186, "touch": 186}
    assert b["ENQUEUE"]["wq worker"] == 4 and b["ENQUEUE"]["kthread"] == 77
    assert b["PICK NEXT"]["aff-fail"] == 7
    assert b["CGRP ENQ"]["cache"] == 100
    assert b["SENS"] == {"direct": 9}


def test_loader_prints_the_parsed_lines():
    """Every counter line the tests read is printed by the loader in this form."""
    src = (REPO / "scx_weightedcg.c").read_text()
    for fmt in ('"SENS     direct:%6llu\\n"', '"BAD      remove:%6llu\\n"',
                '"STARVE   guard:%6llu  touch:%6llu\\n"'):
        assert fmt in src, f"loader format changed: {fmt}"


def test_stat_indices_match_header():
    idx = stat_indices(REPO / "scx_weightedcg.h")
    assert idx["STAT_ACT"] == 0
    assert "STAT_NR" not in idx
    for name in ("STAT_BAD_REMOVAL", "STAT_DIRECT_SENS", "STAT_STARVE_GUARD", "STAT_STARVE_TOUCH"):
        assert name in idx
    assert sorted(idx.values()) == list(range(len(idx)))


def test_percpu_dump_formats():
    # with BTF (formatted) and without (hex bytes)
    btf = [{"key": 0, "values": [{"cpu": 0, "value": 2}, {"cpu": 1, "value": 3}],
            "formatted": {"key": 0, "values": [{"cpu": 0, "value": 2}, {"cpu": 1, "value": 3}]}}]
    raw = [{"key": ["0x01", "0x00", "0x00", "0x00"],
            "values": [{"cpu": 0, "value": ["0x10", "0x00", "0x00", "0x00", "0x00", "0x00", "0x00", "0x00"]},
                       {"cpu": 1, "value": ["0x00", "0x01", "0x00", "0x00", "0x00", "0x00", "0x00", "0x00"]}]}]
    assert sum_percpu_dump(btf) == {0: 5}
    assert sum_percpu_dump(raw) == {1: 0x10 + 0x100}


def test_ejection_regex():
    m = EJECT_RE.search('[ 12.3] sched_ext: BPF scheduler "weightedcg" disabled (runnable task stall)')
    assert m and m["ops"] == "weightedcg" and m["why"] == "runnable task stall"
    assert not EJECT_RE.search("sched_ext: weightedcg: watchdog failed to check in for 30.004s")


def test_sens_naming_rule():
    assert is_sens_name(CG_PARENT / "hw")
    assert is_sens_name(CG_PARENT / "hw" / "x")  # parent contains "hw"
    assert is_sens_name(CG_PARENT / "hw_low")
    assert not is_sens_name(CG_PARENT / "bg")
    assert not is_sens_name(CG_PARENT / "pg")
    assert not is_sens_name(CG_PARENT)


def test_sens_name_matches_scheduler():
    """The harness classifies cgroups with the scheduler's SENS_CGROUP_NAME."""
    header = (REPO / "scx_weightedcg.h").read_text()
    m = re.search(r'#define\s+SENS_CGROUP_NAME\s+"([^"]*)"', header)
    assert m, "SENS_CGROUP_NAME not found in scx_weightedcg.h"
    assert m.group(1) == SENS_NAME


def test_schedstat_delta():
    d = SchedStat(5000, 10, 7) - SchedStat(1000, 5, 2)
    assert (d.cpu_ns, d.slices) == (4000, 5)
    assert str(d) == "cpu +4 us, timeslices +5"


# -- /proc parsing -------------------------------------------------------------

STAT_LINE = ("4242 (a) (b c) R 1 4242 4242 0 -1 4194560 100 0 0 0 7 3 0 0 20 0 1 0 "
             "12345 1000 50 18446744073709551615 1 1 0 0 0 0 0 0 0 0 0 0 17 3 0 0 0 0 0")


def test_parse_stat_comm_with_parentheses():
    comm, fields = parse_stat(STAT_LINE)
    assert comm == "a) (b c"
    assert fields[0] == "R"   # field 3 of proc(5)
    assert fields[36] == "3"  # field 39: the CPU it last ran on


def test_read_stat_of_self_and_of_a_missing_process():
    comm, fields = read_stat(os.getpid())
    assert comm and fields[0] == "R"  # reading it, so running
    assert read_stat(os.getpid(), os.getpid())[0] == comm
    assert read_stat(2 ** 22 + 1) is None  # above pid_max
    assert proc_state(2 ** 22 + 1) == "" and last_cpu(2 ** 22 + 1) == -1


def test_last_cpu_is_an_allowed_cpu():
    assert last_cpu(os.getpid()) in os.sched_getaffinity(0)


def _wait_state(pid, states, timeout=5.0):
    end = time.monotonic() + timeout
    while proc_state(pid) not in states and time.monotonic() < end:
        time.sleep(0.01)
    return proc_state(pid)


def test_proc_state_and_alive_through_a_process_life():
    p = subprocess.Popen(["sleep", "30"])
    try:
        assert _wait_state(p.pid, ("S",)) == "S" and alive(p.pid)
        p.kill()
        assert _wait_state(p.pid, ("Z",)) == "Z" and not alive(p.pid)  # dead, not reaped
    finally:
        p.kill()
        p.wait()
    assert proc_state(p.pid) == "" and not alive(p.pid)


def test_task_tree_states_lists_children():
    p = subprocess.Popen(["sh", "-c", "sleep 30 & wait"])
    try:
        end = time.monotonic() + 30  # the exec of sleep can be slow, e.g. over 9p in a VM
        while True:
            tree = task_tree_states(p.pid)
            kids = [v for k, v in tree.items() if k != p.pid]
            # a fresh child is still "sh", and runs until it sleeps as "sleep"
            done = len(kids) == 1 and kids[0].startswith("S ") and kids[0].endswith(" sleep")
            if done or time.monotonic() >= end:
                break
            time.sleep(0.01)
        assert tree[p.pid].endswith(" sh")
        assert done, tree
    finally:
        subprocess.run(["pkill", "-KILL", "-P", str(p.pid)])
        p.kill()
        p.wait()


def test_runnable_tasks_finds_the_reader():
    """The thread reading /proc is running, so it lists itself."""
    assert os.getpid() in {pid for pid, _, _ in stats.runnable_tasks()}


# -- counter check -------------------------------------------------------------

def _counters(sens, bg=None, pending=None, boost=None):
    n = len(sens)
    return [{"sens_cnt": sens[i], "bg_cnt": (bg or [0] * n)[i], "bg_cnt_pending": (pending or [0] * n)[i],
             "pi_boost_cnt": (boost or [0] * n)[i]} for i in range(n)]


@pytest.fixture
def fake_counters(monkeypatch):
    """Feed counter_leak() a sequence of readings instead of the BPF map."""
    readings = []
    monkeypatch.setattr(stats, "cpu_counters", lambda ncpus: readings.pop(0) if len(readings) > 1 else readings[0])
    monkeypatch.setattr(stats.time, "sleep", lambda s: None)
    return readings


def test_counter_leak_at_rest(fake_counters):
    fake_counters.append(_counters([0, 0, 0, 0]))
    assert stats.counter_leak(4) is None


def test_counter_leak_allows_bpftool(fake_counters):
    """bpftool reads the map as a time-sensitive task: one time-sensitive count is not a leak."""
    fake_counters.append(_counters([0, 1, 0, 0]))
    assert stats.counter_leak(4) is None


@pytest.mark.parametrize("reading", [
    _counters([2, 0, 0, 0]),
    _counters([1, 0, 1, 0]),
    _counters([0, 0, 0, 0], bg=[0, 1, 0, 0]),
    _counters([0, 0, 0, 0], pending=[0, 0, 0, 1]),
    _counters([0, 0, 0, 0], boost=[0, 0, 1, 0]),
], ids=["sens-2", "sens-1-1", "bg", "bg-pending", "boost"])
def test_counter_leak_reports_the_last_reading(fake_counters, reading):
    fake_counters.append(reading)
    leak = stats.counter_leak(4, reads=3)
    assert leak == {k: [r[k] for r in reading] for k in stats.COUNTERS}


def test_counter_leak_without_sens_driver(fake_counters):
    """With the driver outside the time-sensitive tier, no time-sensitive count may be left ..."""
    fake_counters.append(_counters([0, 1, 0, 0]))
    assert stats.counter_leak(4, reads=2, sens_allowed=0, bg_allowed=1) == {
        "sens_cnt": [0, 1, 0, 0], "bg_cnt": [0] * 4, "bg_cnt_pending": [0] * 4, "pi_boost_cnt": [0] * 4}


@pytest.mark.parametrize("bg, pending", [([1, 0, 0, 0], [0] * 4), ([0] * 4, [0, 0, 1, 0])],
                         ids=["running", "pending"])
def test_counter_leak_allows_a_bg_bpftool(fake_counters, bg, pending):
    """... but its bpftool is then a background task: one background count is not a leak."""
    fake_counters.append(_counters([0] * 4, bg=bg, pending=pending))
    assert stats.counter_leak(4, sens_allowed=0, bg_allowed=1) is None


def test_counter_leak_two_bg_counts_with_bg_driver(fake_counters):
    fake_counters.append(_counters([0] * 4, bg=[1, 0, 0, 0], pending=[0, 1, 0, 0]))
    assert stats.counter_leak(4, reads=2, sens_allowed=0, bg_allowed=1) is not None


def test_counter_leak_without_lock_hinting(fake_counters):
    """Without LOCK_HINTING, cpu_ctx has no pi_boost_cnt."""
    rows = _counters([0, 0, 2, 0])
    for r in rows:
        del r["pi_boost_cnt"]
    fake_counters.append(rows)
    assert stats.counter_leak(4, reads=2)["pi_boost_cnt"] == [0] * 4


def test_counter_leak_one_clean_reading_is_enough(fake_counters):
    """A task that runs for a moment makes single readings noisy."""
    fake_counters += [_counters([2, 0, 0, 0]), _counters([0, 2, 0, 0]), _counters([0, 0, 0, 0])]
    assert stats.counter_leak(4, reads=5) is None


class FakeCgroup:
    """Records the pids moved into it, as Cgroup.add() would."""

    def __init__(self, name, moves):
        self.name, self.moves = name, moves

    def add(self, pid):
        self.moves.append((self.name, pid))


@pytest.fixture
def driver(fake_counters, monkeypatch):
    """(sens, bg, moves): the cgroups that driver_counter_leak() moves the driver between."""
    monkeypatch.setattr(stats, "runnable_tasks", lambda: [(1, 0, "python3")])
    moves = []
    return FakeCgroup("sens", moves), FakeCgroup("bg", moves), moves


def test_driver_counter_leak_at_rest(fake_counters, driver):
    sens, bg, moves = driver
    fake_counters.append(_counters([0, 1, 0, 0]))
    assert stats.driver_counter_leak(4, sens, bg) == (None, None)
    assert moves == []


def test_driver_counter_leak_cleared_outside_sens(fake_counters, driver):
    """The time-sensitive driver and its bpftool: 2 time-sensitive counts, gone with the driver
    in background, where bpftool is a background task. The driver goes back to time-sensitive
    afterwards."""
    sens, bg, moves = driver
    fake_counters += [_counters([2, 0, 0, 0])] * 10 + [_counters([0] * 4, bg=[1, 0, 0, 0])]
    leak, first = stats.driver_counter_leak(4, sens, bg)
    assert leak is None
    assert first["sens_cnt"] == [2, 0, 0, 0] and first["runnable (pid, cpu, comm)"] == [(1, 0, "python3")]
    assert [m[0] for m in moves] == ["bg", "sens"]


def test_driver_counter_leak_still_there_outside_sens(fake_counters, driver):
    sens, bg, moves = driver
    fake_counters += [_counters([2, 0, 0, 0])] * 10 + [_counters([1, 0, 0, 0])]
    leak, first = stats.driver_counter_leak(4, sens, bg)
    assert leak["sens_cnt"] == [1, 0, 0, 0]
    assert leak["first reading (driver time-sensitive)"]["sens_cnt"] == [2, 0, 0, 0]
    assert [m[0] for m in moves] == ["bg", "sens"]


def test_driver_counter_leak_stays_sens_if_every_cpu_counts_sens(fake_counters, driver):
    """No CPU would run a background driver: it must not leave the time-sensitive tier."""
    sens, bg, moves = driver
    fake_counters.append(_counters([3, 1, 2, 1]))
    leak, first = stats.driver_counter_leak(4, sens, bg)
    assert leak["sens_cnt"] == [3, 1, 2, 1] and moves == []


def test_driver_counter_leak_sens_only(fake_counters, driver):
    """With check_bg=False, running background tasks are no leak."""
    sens, bg, moves = driver
    fake_counters.append(_counters([1, 0, 0, 0], bg=[1, 1, 1, 1], pending=[0, 1, 0, 0]))
    assert stats.driver_counter_leak(4, sens, bg, check_bg=False) == (None, None)


# -- bpftool readers -----------------------------------------------------------

class FakeBpftool:
    """Answers the bpftool commands of ufs.stats from canned JSON."""

    def __init__(self, progs, maps, dumps):
        self.progs, self.maps, self.dumps, self.calls = progs, maps, dumps, []

    def __call__(self, *args):
        self.calls.append(args)
        if args == ("prog", "show"):
            return self.progs
        if args == ("map", "show"):
            return self.maps
        if args[:2] == ("map", "dump"):
            return self.dumps[args[2:]]
        raise AssertionError(f"unexpected bpftool call {args}")


def test_find_map_prefers_the_schedulers_map(monkeypatch):
    fake = FakeBpftool(
        progs=[{"type": "struct_ops", "name": "enqueue", "map_ids": [7, 8]},
               {"type": "struct_ops", "name": "other_sched_op", "map_ids": [20]},
               {"type": "kprobe", "name": "enqueue", "map_ids": [30]}],
        maps=[{"id": 7, "name": "stats"}, {"id": 20, "name": "stats"}, {"id": 30, "name": "stats"},
              {"id": 8, "name": "cpu_ctx"}],
        dumps={})
    monkeypatch.setattr(stats, "_bpftool", fake)
    assert stats.find_map("stats") == 7    # not the newer 20 or 30: not ours
    assert stats.find_map("cpu_ctx") == 8


def test_find_map_falls_back_to_the_newest_and_fails_without_one(monkeypatch):
    fake = FakeBpftool(progs=[], maps=[{"id": 3, "name": "stats"}, {"id": 9, "name": "stats"}], dumps={})
    monkeypatch.setattr(stats, "_bpftool", fake)
    assert stats.find_map("stats") == 9
    with pytest.raises(RuntimeError, match="is the scheduler loaded"):
        stats.find_map("cpu_ctx")


def test_stats_read_and_delta(monkeypatch):
    idx = stat_indices(REPO / "scx_weightedcg.h")
    direct = idx["STAT_DIRECT_SENS"]
    fake = FakeBpftool(
        progs=[{"type": "struct_ops", "name": "dispatch", "map_ids": [5]}],
        maps=[{"id": 5, "name": "stats"}],
        dumps={("id", "5"): [{"key": direct, "values": [{"cpu": 0, "value": 2}, {"cpu": 1, "value": 1}]}]})
    monkeypatch.setattr(stats, "_bpftool", fake)
    r = stats.Stats(REPO / "scx_weightedcg.h").read()
    assert r["STAT_DIRECT_SENS"] == 3 and r["STAT_ACT"] == 0
    assert set(r) == set(idx)
    assert stats.Stats.delta({"a": 1, "b": 5}, {"a": 4, "b": 5}) == {"a": 3, "b": 0}


def test_cpu_counters_orders_by_cpu(monkeypatch):
    rows = [{"formatted": {"key": k, "value": {"sens_cnt": k * 10, "bg_cnt": 0, "bg_cnt_pending": 0}}}
            for k in (2, 0, 1)]
    fake = FakeBpftool(progs=[{"type": "struct_ops", "name": "running", "map_ids": [4]}],
                       maps=[{"id": 4, "name": "cpu_ctx"}], dumps={("id", "4"): rows})
    monkeypatch.setattr(stats, "_bpftool", fake)
    assert [r["sens_cnt"] for r in stats.cpu_counters(3)] == [0, 10, 20]


# -- workloads -----------------------------------------------------------------

def test_stress_ng_changes_affinity(monkeypatch):
    seen = {}
    monkeypatch.setattr(load, "in_cgroup", lambda cg, argv, **kw: seen.update(cg=cg, argv=argv, kw=kw))
    load.stress_ng("CG", 20, workers=3)
    argv = seen["argv"]
    assert seen["cg"] == "CG" and argv[:3] == ["stress-ng", "-t", "20"]
    assert argv[argv.index("-c") + 1] == "3" and argv[argv.index("-f") + 1] == "3"  # -f is --fork
    assert argv[argv.index("--affinity") + 1] == "1" and "--aggressive" in argv
    assert seen["kw"]["stdout"] == subprocess.PIPE


def test_affinity_hopper_changes_its_mask():
    """The mixed-masks workload runs, ends by itself, and switches masks."""
    out = subprocess.run(load.affinity_hopper(0.3), capture_output=True, text=True, timeout=30, check=True)
    assert int(out.stdout) > (0 if len(os.sched_getaffinity(0)) > 1 else -1)


def test_workloads_end_by_themselves():
    """A hung driver must not leave time-sensitive busy loops behind (LOAD_MAX_S)."""
    for argv in (load.busy(1), load.bursty(1, 10)):
        assert subprocess.run(argv, timeout=10).returncode == 0


# -- limits --------------------------------------------------------------------

@pytest.mark.parametrize("value, vm", [("1", True), ("0", False), ("", False)])
def test_in_vm_override(monkeypatch, value, vm):
    monkeypatch.setenv("UFS_TEST_VM", value)
    assert limits.in_vm() is vm


def test_env_int(monkeypatch):
    monkeypatch.delenv("UFS_X", raising=False)
    assert limits.env_int("UFS_X", 7) == 7
    monkeypatch.setenv("UFS_X", "12")
    assert limits.env_int("UFS_X", 7) == 12


# -- skip / require -------------------------------------------------------------

def test_skip_skips_without_ufs_require(monkeypatch):
    from ufs import skip

    monkeypatch.delenv("UFS_REQUIRE", raising=False)
    with pytest.raises(pytest.skip.Exception):
        skip("no such tool")


def test_skip_fails_with_ufs_require(monkeypatch):
    from ufs import skip

    monkeypatch.setenv("UFS_REQUIRE", "1")
    with pytest.raises(pytest.fail.Exception, match="no such tool"):
        skip("no such tool")


def test_require_a_missing_tool(monkeypatch):
    monkeypatch.delenv("UFS_REQUIRE", raising=False)
    with pytest.raises(pytest.skip.Exception):
        load.require("no-such-tool-for-ufs")
    monkeypatch.setenv("UFS_REQUIRE", "1")
    with pytest.raises(pytest.fail.Exception):
        load.require("no-such-tool-for-ufs")
    load.require("sh")
