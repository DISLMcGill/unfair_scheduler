"""Align the two hosts by measurement onset. All reported outcomes stay unadjusted."""
from collections import defaultdict
import csv
import json
import re
import statistics

from . import results


def counter_delta(rows, key):
    return rows[-1][key] - rows[0][key]


def processor_metrics(folder, seconds):
    if not all((folder / f).is_file() for f in ("perf.csv", "perf_offset_s")):
        return dict(busy_frequency_ratio=None, cache_misses=None, cache_refs=None)
    offset = float((folder / "perf_offset_s").read_text())
    counts = defaultdict(int)
    with (folder / "perf.csv").open() as f:
        for line in csv.reader(f):
            if (len(line) > 3 and line[1].isdigit() and re.fullmatch(r"\s*[0-9]+(?:\.[0-9]+)?", line[0])
                    and 1 <= float(line[0]) - offset <= seconds):
                counts[line[3]] += int(line[1])
    ratio = counts["msr/aperf/"]/counts["msr/mperf/"] if counts["msr/mperf/"] else None
    return dict(busy_frequency_ratio=ratio, cache_misses=counts.get("cache-misses"),
                cache_refs=counts.get("cache-references"))


def host_metrics(rows):
    a, b = rows[0], rows[-1]
    seconds = b["s"] - a["s"]
    ticks = [y-x for x,y in zip(a["cpu"]["cpu"], b["cpu"]["cpu"])]
    temp = [max(r["temp_mc"]) for r in rows if r["temp_mc"]]
    sensors = [k for k in ("core_throttles", "pkg_throttles") if a[k] and len(a[k]) == len(b[k])]
    pressure = seconds > 0 and all("io_some" in x["psi_us"] for x in (a, b))
    return dict(peak_c=max(temp)/1000 if temp else None,
                throttles=sum(sum(b[k])-sum(a[k]) for k in sensors) if sensors else None,
                busy_pct=100*(1-sum(ticks[3:5])/sum(ticks)) if sum(ticks) else None,
                interrupts=counter_delta([r["cpu"] for r in rows], "intr"),
                retrans=(counter_delta([a["tcp"], b["tcp"]], "RetransSegs")
                         if all("RetransSegs" in x["tcp"] for x in (a,b)) else None),
                io_stall_pct=100*(b["psi_us"]["io_some"]-a["psi_us"]["io_some"])/1e6/seconds if pressure else None,
                probe_ms=statistics.mean(r["cost_ms"] for r in rows))


def disk_metrics(rows, device):
    devices = [r["disk"].get(device) for r in rows]
    if not all(devices):
        return dict(data_device=device, disk_write_mib=None, disk_mean_write_ms=None, disk_reads=None)
    d = [y-x for x, y in zip(devices[0], devices[-1])]
    return dict(data_device=device, disk_write_mib=d[6]/2048,
                disk_mean_write_ms=d[7]/d[4] if d[4] else None, disk_reads=d[0])


def server_retries(path):
    # The BenchBase console histogram covers warmup AND measurement.
    section = path.read_text().partition("Rejected Transactions (Server Retry)")[2]
    if not section:
        return None
    return sum(map(int, re.findall(r"\[\s*(\d+)\]", section.split("\n\n")[0])))


def inspect_trial(row):
    folder = results.ROOT / "experiments" / row["experiment"] / "run_001"
    meta = results.record(row["experiment"])
    seconds = meta["config"]["seconds"]
    server, client = [json.loads((folder / f"{name}.json").read_text())
                     for name in ("server", "client")]

    def measured(samples):
        return [r for r in samples if 0 <= r["s"] < seconds and "error" not in r]

    db = measured(server["postgres"])
    g, s = measured(server["samples"]), measured(client["samples"])
    if min(len(g), len(s)) < max(2, seconds*.8) or len(db) < seconds*8:
        raise ValueError(f"Too few telemetry samples for {row['experiment']}")
    out = dict(row)
    for host, side in ((g, "server"), (s, "client")):
        out.update({side+"_"+k:v for k,v in host_metrics(host).items()})
    out.update(disk_metrics(g, server.get("device")))
    for k in ("wal", "hits", "reads", "checkpoints", "checkpoint_writes", "sync_ms",
              "syncs", "commits", "rollbacks", "deadlocks"):
        out["pg_"+k] = counter_delta(db, k)
    waits = [r["waits"] or [] for r in db]
    clients = meta["config"]["clients"]
    all_wal = sum(len(w) == clients and all("wal" in x.lower() for x in w) for w in waits)
    out["all_wal_pct"] = 100*all_wal/len(waits)
    for code in ("IO:WalSync", "LWLock:WALWrite", "Client:ClientRead", "running", "Lock:transactionid"):
        out[code] = 100*sum(w.count(code) for w in waits)/max(1,sum(map(len,waits)))
    out["server_retries_including_warmup"] = server_retries(folder / "client.log")
    tcp = [r["postgres_tcp"] for r in g if r.get("postgres_tcp")
           and r["postgres_tcp"]["connections"] == clients]
    out["tcp_rtt_ms"] = statistics.median(r["rtt_ms"] for r in tcp) if tcp else None
    out["tcp_retrans"] = counter_delta(tcp, "retrans") if tcp else None
    for group in ("hw", "lw"):
        if not row["burns"] and group == "lw":
            continue
        snapshots = [r["tasks"][group] for r in g]
        for j, field in enumerate(("cpu_ns", "wait_ns", "switches", "migrations")):
            values = [(snapshots[0][pid][j],
                       next(snap[pid][j] for snap in reversed(snapshots) if pid in snap))
                      for pid in snapshots[0]]
            out[group+"_"+field] = (sum(end - start for start, end in values)
                                    if values and all(None not in v for v in values) else None)
    pauses = measured(client["pauses"])
    out["gc_ms"] = sum(x["ms"] for x in pauses if x["gc"])
    out["longest_safepoint_ms"] = max((x["ms"] for x in pauses), default=0)
    out.update(processor_metrics(folder, seconds))
    return out


def display(rows):
    print(f"{sum(r['vacuum'] for r in rows)}/{len(rows)} trials with vacuum activity")
