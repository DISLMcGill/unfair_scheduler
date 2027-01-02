"""Figure 7. A native, host-wide scheduler workload, independent of the database."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import subprocess as sp

from . import BENCHMARK_DIR, topology

REVISION = "6300b8f3a8922c61ea6bb2cdfa1901a42c0cc6fc"
SOURCE = BENCHMARK_DIR / "tools/schbench"
BINARY = SOURCE / "schbench"
CGROUP = Path("/sys/fs/cgroup")
LATENCIES = {f"{name}_{key}_us": f"{report}_latency_pct{percentile}"
             for name, report in (("wake", "wakeup"), ("request", "request"))
             for key, percentile in (("p50", "50.0"), ("p99", "99.0"), ("p999", "99.9"))}


def cpus():
    # Upstream sizes its lock array by get_nprocs(), then indexes it by CPU ID.
    online = topology.cpu_list(topology.SYSTEM / "cpu/online")
    if not online or online != set(range(len(online))):
        raise topology.InsufficientCPUs("this schbench revision needs contiguous online CPU IDs from 0")
    if os.sched_getaffinity(0) != online:
        raise topology.InsufficientCPUs("schbench needs access to all online logical CPUs")
    return sorted(online)


@contextmanager
def background():
    """Only schbench enters this new default-weight cgroup. Never move the runner."""
    group = CGROUP / ("ufs-schbench-" + secrets.token_hex(8))
    sp.run(["sudo", "-n", "mkdir", "-m", "755", group], check=True, timeout=10)
    try:
        if (group / "cpu.weight").read_text().strip() != "100":
            raise RuntimeError("schbench requires the default cgroup weight of 100")
        yield group
    finally:
        sp.run(["sudo", "-n", "rmdir", group], check=True, timeout=10)


def check():
    if not os.access(BINARY, os.X_OK) or not (SOURCE / ".git").exists():
        raise RuntimeError("Install the pinned schbench in tools/schbench. See README.md#schbench")
    rev = sp.check_output(["git", "rev-parse", "HEAD"], cwd=SOURCE, text=True).strip()
    if rev != REVISION or sp.run(["git", "diff", "--quiet", "HEAD"], cwd=SOURCE).returncode:
        raise RuntimeError(f"Rebuild schbench from the clean revision {REVISION}")
    if os.sched_getscheduler(0) != os.SCHED_OTHER or os.nice(0) != 0:
        raise RuntimeError("Run schbench under SCHED_OTHER at nice 0")
    if "cpu" not in (CGROUP / "cgroup.subtree_control").read_text().split():
        raise RuntimeError("Enable the cgroup v2 CPU controller for schbench")
    with background():
        pass
    return dict(kernel=platform.release(), host=platform.node(), schbench_commit=rev,
                schbench_sha256=hashlib.sha256(BINARY.read_bytes()).hexdigest())


def duration(cfg, phase):
    return cfg["calibration" if phase == "calibration" else "seconds"]


def command(cfg, phase):
    args = ["./schbench", "-F", str(cfg["footprint_kb"]), "-n", str(cfg["operations"])]
    if phase == "calibration":
        args.append("--calibrate")
    return args + ["-r", str(duration(cfg, phase)), "-j", "-"]


def parse(folder, phase, cfg, ops):
    """Use cumulative final percentiles and the average rate, not a histogram bin."""
    report = json.loads((folder / f"{phase}.json").read_text())
    log = (folder / f"{phase}.log").read_text()
    try:
        data = report["int"]
        latencies = {key: data[name] for key, name in LATENCIES.items()}
        elapsed = data["runtime"]
        active = report["normal"]["sched_ext"]
        cmdline = report["normal"]["cmdline"]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Incomplete schbench {phase} report") from exc
    if cmdline != " ".join(command(cfg, phase)):
        raise ValueError(f"Unexpected schbench {phase} command")
    if active not in ops or elapsed != duration(cfg, phase):
        raise ValueError(f"Unexpected schbench {phase} scheduler or duration: {active}, {elapsed}s")
    rates = re.findall(r"^average rps: ([0-9]+(?:\.[0-9]+)?)$", log, re.M)
    threads = re.findall(r"^setting worker threads to (\d+)$", log, re.M)
    if (threads != [str(len(cfg["cpus"]))] or len(rates) != 1 or float(rates[0]) <= 0
            or any(type(v) is not int or v < 0 for v in latencies.values())):
        raise ValueError(f"Invalid schbench {phase} counters or worker count")
    return dict(schbench_req_s=float(rates[0]), **latencies)


def read_trial(folder, cfg, ops):
    parse(folder, "calibration", cfg, ops)
    return parse(folder, "measurement", cfg, ops)


# The shell joins the cgroup before exec and thread creation. Only tee is privileged.
JOIN = 'echo "$$" | sudo -n tee "$1/cgroup.procs" >/dev/null; shift; exec "$@"'


def run(folder, cfg, ops, verify):
    with background() as group:
        for phase in ("calibration", "measurement"):
            if cpus() != cfg["cpus"] or hashlib.sha256(BINARY.read_bytes()).hexdigest() != cfg["schbench_sha256"]:
                raise RuntimeError("CPU availability or schbench binary changed after preflight")
            args = command(cfg, phase)
            seconds = duration(cfg, phase)
            print(f"schbench {phase} ({seconds}s)", flush=True)
            with (folder / f"{phase}.log").open("w") as log, (folder / f"{phase}.json").open("w") as out:
                sp.run(["sh", "-ec", JOIN, "schbench", group, *args], cwd=SOURCE,
                       stdin=sp.DEVNULL, stdout=out, stderr=log, check=True, timeout=seconds + 30)
            verify()
            row = parse(folder, phase, cfg, ops)
    return row
