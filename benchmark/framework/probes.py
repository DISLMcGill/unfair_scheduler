"""Read-only Linux probes shared by both container helpers (standard library only)."""
import csv
import os
from pathlib import Path
import re
import statistics
import subprocess
import threading
import time


def values(path):
    return Path(path).read_text().split()


def task_times(pids):
    result = {}
    for pid in pids:
        try:
            path = Path(f"/proc/{pid}")
            runtime, wait, switches = map(int, values(path / "schedstat"))
            migrations = re.search(r"se.nr_migrations\s+:\s+(\d+)", (path / "sched").read_text())
            result[pid] = [runtime, wait, switches, int(migrations[1]) if migrations else None]
        except (OSError, ValueError):
            continue  # a backend can exit in the last sample
    return result


def network():
    lines = optional_lines("/proc/net/snmp")
    for header, data in zip(lines, lines[1:]):
        if header.startswith("Tcp:") and data.startswith("Tcp:"):
            counters = dict(zip(header.split(), data.split()))
            return {k: int(counters[k]) for k in ("OutSegs", "RetransSegs", "InSegs")}
    return {}


def sockets():
    # Keep only numeric TCP statistics, never endpoints or process names.
    data = subprocess.check_output(["ss", "-tinH", "state", "established",
                                    "sport", "=", ":" + os.environ.get("PGPORT", "5432")],
                                   text=True, timeout=1)
    rtts = [float(x) for x in re.findall(r"\brtt:([\d.]+)/", data)]
    return dict(connections=len(rtts), rtt_ms=statistics.median(rtts) if rtts else None,
                worst_rtt_ms=max(rtts, default=None),
                retrans=sum(map(int, re.findall(r"\bretrans:\d+/(\d+)", data))))


def optional_lines(path):
    try:
        return Path(path).read_text().splitlines()
    except OSError:
        return []


def data_device():
    """Identify a data mount's logical block device without summing RAID members."""
    mount = Path(os.environ.get("PGDATA", "/var/lib/postgresql/data"))
    sources = {}
    for line in optional_lines("/proc/self/mountinfo"):
        fields, fs = line.split(" - ", 1)
        path = Path(fields.split()[4])
        if path == mount or path in mount.parents:
            sources[path] = fs.split()[1]
    if sources:
        name = sources[max(sources, key=lambda p: len(p.parts))]
        if name.startswith("/dev/"):
            return Path(name).name
    return None


def sample(cpus, sensors, groups):
    cpu_stats = {}
    for line in Path("/proc/stat").read_text().splitlines():
        key, *data = line.split()
        if key == "cpu" or (key.startswith("cpu") and int(key[3:]) in cpus):
            cpu_stats[key] = list(map(int, data[:8]))
        elif key in ("intr", "ctxt", "softirq", "procs_running"):
            cpu_stats[key] = int(data[0])
    pressure = {}
    for which in ("cpu", "io", "memory"):
        path = Path("/proc/pressure") / which
        for line in optional_lines(path):
            pressure[which + "_" + line.split()[0]] = int(line.split("total=")[1])
    disks = {}
    for line in optional_lines("/proc/diskstats"):
        _, _, device, *fields = line.split()
        if len(fields) >= 7 and not device.startswith(("loop", "ram")):
            disks[device] = list(map(int, fields))
    out = dict(cpu=cpu_stats, psi_us=pressure, disk=disks, tcp=network(),
               load=float(values("/proc/loadavg")[0]),
               tasks={name: task_times(pids) for name, pids in groups.items()})
    for name, paths in sensors.items():
        try:
            out[name] = [int(p.read_text()) for p in paths]
        except OSError:
            out[name] = []
    if groups.get("hw"):
        try:
            out["postgres_tcp"] = sockets()
        except (OSError, subprocess.SubprocessError):
            out["postgres_tcp"] = None
    return out


class Monitor:
    """Use a separate clock per host and align to the local measurement event."""

    def __init__(self, cpus, **groups):
        self.groups = groups
        self.cpus = cpus
        self.rows = []
        self.done = threading.Event()
        self.origin = None
        self.thread = threading.Thread(target=self.collect, daemon=True)
        self.sensors = {"temp_mc": []}
        for path in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
            if optional_lines(path / "name") in (["coretemp"], ["k10temp"], ["zenpower"]):
                self.sensors["temp_mc"].extend(sorted(path.glob("temp*_input")))
        base = Path("/sys/devices/system/cpu")
        paths = [base / f"cpu{cpu}" for cpu in cpus] if cpus else sorted(base.glob("cpu[0-9]*"))
        for key, sub in [("freq_khz", "cpufreq/scaling_cur_freq"),
                         ("core_throttles", "thermal_throttle/core_throttle_count"),
                         ("pkg_throttles", "thermal_throttle/package_throttle_count")]:
            self.sensors[key] = [p / sub for p in paths if (p / sub).exists()]

    def collect(self):
        while not self.done.is_set():
            start = time.monotonic()
            try:
                row = sample(self.cpus, self.sensors, self.groups)
            except Exception as exc:
                row = {"error": type(exc).__name__}
            self.rows.append(dict(row, mono=start, cost_ms=1000 * (time.monotonic() - start)))
            self.done.wait(max(0.1, 1 + start - time.monotonic()))

    def start(self):
        self.thread.start()

    def mark(self):
        self.origin = time.monotonic()
        self.epoch = time.time()

    def finish(self):
        self.done.set()
        self.thread.join(3)
        if self.thread.is_alive() or not self.origin:
            raise RuntimeError("Monitor failed to stop or missed measurement start")
        for row in self.rows:
            row["s"] = round(row.pop("mono") - self.origin, 4)
        return dict(epoch=self.epoch, samples=self.rows, device=data_device(),
                    sensors={k: [str(p) for p in paths] for k, paths in self.sensors.items()})


def transaction_bins(path, start_time):
    """Keep 1 s timing and tail counts. BenchBase writes fractional Unix seconds."""
    bins = {}
    with path.open() as stream:
        for row in csv.reader(stream):
            if not row or not row[0].isdigit():
                continue
            start, us = float(row[2]), int(row[3])
            # Also accept BenchBase versions using integer microseconds.
            if start > 1e12:
                start /= 1e6
            idx = int((start - start_time) // 1)
            item = bins.setdefault(idx, dict(n=0, latency_us=0, max_us=0, over_50ms=0,
                                             over_100ms=0, slow_workers=set(), stalls=[]))
            item["n"] += 1
            item["latency_us"] += us
            item["max_us"] = max(us, item["max_us"])
            item["over_50ms"] += us > 50000
            item["over_100ms"] += us > 100000
            if us > 50000:
                item["slow_workers"].add(int(row[4]))
                item["stalls"].append([round(start - start_time, 6), us, int(row[4])])
    for item in bins.values():
        item["slow_workers"] = len(item["slow_workers"])
    return bins


# Avoid asking for query text or elevated database privileges. This works on
# the server's PostgreSQL 17. Shared stats can lag live wait events by ~1 second.
PG_SAMPLE = """
SELECT json_build_object(
  'epoch',extract(epoch FROM clock_timestamp()),
  'waits',(SELECT json_agg(coalesce(wait_event_type||':'||wait_event, 'running')) FROM pg_stat_activity
           WHERE pid IN ({pids})),
  'vacuum',(SELECT count(*) FROM pg_stat_progress_vacuum WHERE datname=current_database()),
  'autovacuum',(SELECT count(*) FROM pg_stat_activity
                WHERE backend_type='autovacuum worker' AND datname=current_database()),
  'wal',pg_current_wal_insert_lsn()-'0/0'::pg_lsn,
  'syncs',wal_sync, 'wal_buffers_full',wal_buffers_full,
  'checkpoints',num_timed+num_requested, 'checkpoint_writes',buffers_written,
  'sync_ms',sync_time, 'reads',blks_read, 'hits',blks_hit,
  'commits',xact_commit, 'rollbacks',xact_rollback, 'deadlocks',deadlocks)
FROM pg_stat_database CROSS JOIN pg_stat_checkpointer CROSS JOIN pg_stat_wal
WHERE datname=current_database()
"""


class DatabaseMonitor:
    def __init__(self, psql, pids, limit):
        import tempfile
        self.out = tempfile.TemporaryFile(mode="w+")
        self.proc = psql(PG_SAMPLE.format(pids=",".join(str(int(pid)) for pid in pids)),
                         monitor=self.out, timeout=limit)

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        self.out.close()

    def finish(self, epoch):
        import json
        if self.proc.poll() is not None:
            raise RuntimeError("PostgreSQL probe exited early")
        self.proc.terminate()
        self.proc.wait(timeout=5)
        self.out.seek(0)
        data = []
        for line in self.out:
            if line.startswith("{") and line.endswith("}\n"):
                row = json.loads(line)
                row["s"] = round(row.pop("epoch") - epoch, 4)
                data.append(row)
        if not data:
            raise RuntimeError("Missing PostgreSQL samples")
        return data
