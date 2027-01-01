"""Orchestration on the database server. All workload processes have independent lifetimes."""
from contextlib import contextmanager, ExitStack
import hashlib
import json
from pathlib import Path
import platform
import queue
import re
import shlex
import shutil
import subprocess as sp
import sys
import threading
import time

from . import BENCHMARK_DIR, FRAMEWORK_DIR, config, schbench
from .server import cpu_mask

REPO = BENCHMARK_DIR.parent
SCX = Path("/sys/kernel/sched_ext")
CG = Path("/sys/fs/cgroup/parent")
GROUPS = ("hw", "lw")
SOURCES = ("scx_ufs.bpf.c", "scx_ufs.c", "scx_ufs.h", "Makefile")
# The names in commits before the rename to scx_ufs
OLD_SOURCES = ("scx_weightedcg.bpf.c", "scx_weightedcg.c", "scx_weightedcg.h", "Makefile")
OPS_NAMES = ("ufs", "weightedcg")


def read(path):
    return path.read_text().strip()


def require(test, message):
    if not test:
        raise RuntimeError(message)


def helper(side, cfg, token=None):
    """Send code over stdin. Leave the pipe open for control and disconnect detection."""
    server = side == "server"
    if side not in ("server", "client"):
        raise ValueError("Unknown helper")
    site = config.load()
    require(cfg["endpoint"] == site.endpoint(), "Deployment changed after preflight")
    cmd = ["docker", "exec", "-i", "-w", "/home/build/benchbase"]
    cmd += ["-u", "0", site.server_container] if server else [site.client_container]
    cmd += ["python3", "-u", "-c", "import json; exec(json.loads(input()))",
            json.dumps(cfg, separators=(",", ":"))]
    if token:
        cmd.append(token)
    probes = (FRAMEWORK_DIR / "probes.py").read_text() if cfg.get("instrument") else ""
    code = json.dumps(probes + "\n" + (FRAMEWORK_DIR / f"{side}.py").read_text()) + "\n"
    if not server and not site.local:
        cmd = site.ssh_command() + [shlex.join(cmd)]
    return cmd, code


def check_idle(*, database=True):
    require(read(SCX / "state") == "disabled", "Another sched_ext scheduler is attached")
    if not database:
        return
    for group in GROUPS:
        require(not read(CG / group / "cgroup.procs"), f"Existing tasks in {group}")


def check(cfg):
    native = cfg.get("workload") == "schbench"
    check_idle(database=not native)
    if cfg["scheduler"] == "ufs":
        for executable in ("make", "clang", "bpftool", "sudo", "pkg-config"):
            require(shutil.which(executable), f"Missing {executable}")
        require((REPO / "vmlinux.h").exists() and (REPO / kernel_dir()).is_dir(),
                "Missing build headers. See the scheduler build instructions in ../README.md")
        sp.run(["sudo", "-n", "true"], timeout=5, check=True)
    if native:
        return schbench.check()
    site = config.load()
    cfg = dict(cfg, endpoint=site.endpoint())
    require(site.local == ("client_cpus" in cfg), "Client mode changed after CPU selection")
    require(shutil.which("docker"), "Missing docker")
    if not site.local:
        require(shutil.which("ssh"), "Missing ssh")
    require(sp.check_output(["docker", "inspect", "-f", "{{.HostConfig.PidMode}}",
                             site.server_container], timeout=10, text=True).strip() == "host",
            "Server container must share host PIDs")
    topology = [read(Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list"))
                for cpu in cfg["cpus"]]
    require(len(set(topology)) == len(topology), "CPU selection includes SMT siblings")
    info = dict(kernel=platform.release(), host=platform.node(), topology=topology,
                endpoint=cfg["endpoint"])
    if cfg["scheduler"] == "rr":
        info["rr"] = rr_settings()
    instances = []
    for side in ("server", "client"):
        cmd, code = helper(side, cfg)
        out = sp.check_output(cmd, input=code, text=True, timeout=30)
        reply = json.loads(out)
        info[side] = reply["details"]
        instances.append(reply.get("instance"))
        print(f"{side}: ready", flush=True)
    require(instances[0] and instances[0] == instances[1],
            "The server and client reached different PostgreSQL instances")
    return info


def rr_settings():
    return dict(priority=90, **{
        name: int(read(Path("/proc/sys/kernel") / name))
        for name in ("sched_rr_timeslice_ms", "sched_rt_runtime_us", "sched_rt_period_us")
    })


def kernel_dir():
    return "linux-" + re.split("[-+]", platform.release(), maxsplit=1)[0]


def build(folder, source, commit, *, snapshot=False):
    """Build in a private directory. Git and an optional patch identify the inputs."""
    if snapshot:
        files = sp.check_output(["git", "ls-tree", "--name-only", commit], cwd=REPO, text=True)
        old = SOURCES[0] not in files.split()
        for file in OLD_SOURCES if old else SOURCES:
            (source / file).write_bytes(sp.check_output(
                ["git", "show", f"{commit}:{file}"], cwd=REPO))
        if old:
            (source / "scx_ufs").symlink_to("scx_weightedcg")
    else:
        diff_cmd = ["git", "diff", "--binary", "--no-ext-diff", commit, "--", *SOURCES]
        diff = sp.check_output(diff_cmd, cwd=REPO)
        for file in SOURCES:
            shutil.copyfile(REPO / file, source / file)
        require(diff == sp.check_output(diff_cmd, cwd=REPO), "Scheduler changed during build setup")
        if diff:
            (folder / "scheduler.patch").write_bytes(diff)
    for file in ("vmlinux.h", kernel_dir()):
        (source / file).symlink_to(REPO / file)
    # Loader runs ./clear_traces.sh unconditionally. Leave host trace data intact.
    (source / "clear_traces.sh").symlink_to("/usr/bin/true")
    with (folder / "build.log").open("w") as log:
        for target in ("build", "loader"):
            sp.run(["make", "-j1", target], cwd=source, stdout=log, stderr=sp.STDOUT,
                   check=True, timeout=120)
    return hashlib.sha256((source / "scx_ufs").read_bytes()).hexdigest()


# Keep the loader under a parent with permission to stop it. An EOF, including
# runner death, or a hard deadline takes the same graceful detach path.
SUPERVISOR = """
import select, subprocess, sys, time
proc = subprocess.Popen(['./scx_ufs'], stdin=subprocess.DEVNULL)
deadline = time.monotonic() + int(sys.argv[1])
try:
    while not select.select([sys.stdin], [], [], 0.1)[0]:
        if proc.poll() is not None or time.monotonic() > deadline:
            raise SystemExit('Loader exited early or exceeded deadline')
finally:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if proc.returncode:
        raise SystemExit(proc.returncode)
"""


def verify_scheduler(proc, seq):
    if proc is None:
        require(read(SCX / "state") == "disabled" and read(SCX / "enable_seq") == seq,
                "sched_ext was enabled during a native scheduler trial")
        return
    require(proc.poll() is None and read(SCX / "state") == "enabled"
            and read(SCX / "root/ops") in OPS_NAMES and read(SCX / "enable_seq") == seq,
            "UFS exited, restarted, or was replaced")


@contextmanager
def scheduler(folder, cfg, build_dir=None):
    check_idle(database=cfg.get("workload") != "schbench")
    if cfg["scheduler"] != "ufs":
        seq = read(SCX / "enable_seq")
        verify_scheduler(None, seq)
        name = cfg["scheduler"].upper()
        message = f"{name} with sched_ext disabled (enable_seq {seq})"
        print(message, flush=True)
        (folder / "scheduler.log").write_text(message + "\n")
        if name == "RR":
            require(rr_settings() == cfg["rr"], "RR kernel settings changed")
        yield None, seq
        verify_scheduler(None, seq)
        if name == "RR":
            require(rr_settings() == cfg["rr"], "RR kernel settings changed")
        return
    require(build_dir is not None, "UFS requires an isolated build")
    with (folder / "scheduler.log").open("w") as log:
        cmd = ["sudo", "-n", sys.executable, "-I", "-c", SUPERVISOR, str(cfg["limit"] + 45)]
        proc = sp.Popen(cmd, cwd=build_dir, stdin=sp.PIPE, stdout=log,
                        stderr=sp.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic() + 15
            while read(SCX / "state") != "enabled":
                require(proc.poll() is None and time.monotonic() < deadline,
                        f"UFS failed to attach. See {folder}/scheduler.log")
                time.sleep(0.1)
            seq = read(SCX / "enable_seq")
            verify_scheduler(proc, seq)
            print(f"UFS attached (enable_seq {seq})", flush=True)
            yield proc, seq
        finally:
            proc.stdin.close()
            result = proc.wait(timeout=12)
            require(read(SCX / "state") == "disabled", "UFS failed to detach")
            require(result == 0, f"Loader failed. See {folder}/scheduler.log")


def read_events(stream, side, messages, log):
    with stream, log:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                event = {"event": "log", "line": line.strip()}
            if not isinstance(event, dict) or "event" not in event:
                print(line.rstrip(), file=log, flush=True)
            elif event["event"] == "log":
                print(event["line"], file=log, flush=True)
            else:
                print(json.dumps({k: v for k, v in event.items() if k not in ("files", "data")}),
                      file=log, flush=True)
                messages.put((side, event))
    messages.put((side, {"event": "exit"}))


@contextmanager
def connect(side, cfg, token, folder, messages):
    cmd, code = helper(side, cfg, token)
    proc = sp.Popen(cmd, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.STDOUT, text=True,
                    errors="replace", start_new_session=True)
    reader = threading.Thread(target=read_events, daemon=True,
                              args=(proc.stdout, side, messages, (folder / f"{side}.log").open("w")))
    reader.start()
    try:
        proc.stdin.write(code)
        proc.stdin.flush()
        yield proc
    finally:
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            proc.wait(timeout=15)
        except sp.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        reader.join(2)


def usage(group):
    stats = dict(row.split() for row in (CG / group / "cpu.stat").read_text().splitlines())
    return int(stats["usage_usec"])


class CpuUsage:
    """Track tagged PIDs when a cgroup does not identify a single cohort."""

    def __init__(self, rr):
        self.rr = rr
        self.last_ns = {}
        self.active_workers = set()

    def pid_usage(self, pids):
        live = set()
        for pid in pids:
            try:
                self.last_ns[pid] = int(read(Path(f"/proc/{pid}/schedstat")).split()[0])
                live.add(pid)
            except (FileNotFoundError, ProcessLookupError):
                # Retain the last partial sample through client disconnection.
                pass
        return live, sum(self.last_ns.get(pid, 0) for pid in pids) // 1000

    def sample(self, clients, workers=None):
        if workers is not None:
            # Same-priority tasks share hw, or both run outside hw/lw under RR.
            live, foreground = self.pid_usage(clients)
            self.active_workers, background = self.pid_usage(workers)
            return live, [foreground, background]
        if self.rr:
            live, foreground = self.pid_usage(clients)
            return live, [foreground, usage("lw")]
        return read_pids("hw"), [usage("hw"), usage("lw")]


def read_pids(group):
    return set(map(int, read(CG / group / "cgroup.procs").split()))


def check_same_prio_assignment(cfg, assigned):
    clients, workers = set(assigned["hw"]), set(assigned["lw"])
    require(len(assigned["hw"]) == len(clients) == cfg["clients"]
            and len(assigned["lw"]) == len(workers) == cfg["burns"]
            and clients.isdisjoint(workers), "Invalid same-priority backend assignment")
    rr = cfg["scheduler"] == "rr"
    policy = "SCHED_RR" if rr else "SCHED_OTHER"
    priority = cfg["rr"]["priority"] if rr else 0
    require(assigned["tpcc_policy"] == assigned["udf_policy"] == policy
            and assigned["tpcc_priority"] == assigned["udf_priority"] == priority,
            "Mismatched same-priority policies")


def check_groups(cfg, assigned, tasks):
    """Validate physical cgroups separately from the two logical CPU counters."""
    rr = cfg["scheduler"] == "rr"
    same = cfg.get("same_prio", False)
    if same:
        tasks = [read_pids(group) for group in GROUPS]
    for group, pids in zip(GROUPS, tasks):
        if same:
            allowed = (set(assigned["hw"]) | set(assigned["lw"])
                       if group == "hw" and not rr else set())
        elif group == "hw" and rr:
            require(not read_pids("hw"), "Unexpected tasks in hw during RR")
            continue
        else:
            allowed = set(assigned[group])
        require(pids <= allowed, f"Unexpected tasks in {group}")
        require(int(read(CG / group / "cpu.weight")) == cfg["server"]["weights"][group],
                f"{group} weight changed")
        if pids:
            expected = cpu_mask(cfg["cpus"])
            require(read(CG / group / "cpuset.cpus.effective") == expected,
                    f"{group} CPU set changed")


def trial(folder, cfg, token, build_dir=None):
    folder.mkdir()
    (folder / "token").write_text(token)
    if cfg.get("workload") == "schbench":
        with scheduler(folder, cfg, build_dir) as loader:
            ops = (read(SCX / "root/ops"),) if loader[0] else ("disabled",)
            return schbench.run(folder, cfg, ops, lambda: verify_scheduler(*loader))
    before = [read(CG / group / "cpuset.cpus") for group in GROUPS]
    try:
        with scheduler(folder, cfg, build_dir) as loader:
            return workload(folder, cfg, token, loader)
    finally:
        check_idle()
        for group, original in zip(GROUPS, before):
            require(read(CG / group / "cpuset.cpus") == original,
                    f"Restore {group} cpuset to {original!r}. See {folder}/server.log")


@contextmanager
def counters(folder, cfg):
    """Hardware counters are optional. Keep the error log if perf cannot start."""
    with (folder / "perf.csv").open("w") as log:
        proc = None
        start = time.monotonic()
        if shutil.which("perf") and shutil.which("sudo"):
            events = ["cache-misses", "cache-references"]
            if all(Path("/sys/bus/event_source/devices/msr/events", e).exists()
                   for e in ("aperf", "mperf")):
                events.extend(["msr/aperf/", "msr/mperf/"])
            args = ["sudo", "-n", "perf", "stat", "-a", "-C", ",".join(map(str, cfg["cpus"])),
                    "-I", "1000", "-x", ",", "-e", ",".join(events),
                    "--", "timeout", str(cfg["limit"]), "cat"]
            try:
                proc = sp.Popen(args, stdin=sp.PIPE, stderr=log, stdout=sp.DEVNULL,
                                start_new_session=True)
            except OSError as exc:
                print(exc, file=log)
        if proc is None:
            print("Optional perf counters unavailable", file=log)
        try:
            yield start
        finally:
            if proc is not None:
                proc.stdin.close()
                proc.wait(timeout=8)
            if proc is None or proc.returncode:
                print("Hardware counters unavailable or incomplete. See perf.csv.", flush=True)


def workload(folder, cfg, token, loader):
    messages = queue.Queue()
    deadline = time.monotonic() + cfg["limit"]
    processes = {}
    finished = set()
    seen = set()
    assigned = {}
    accounting = CpuUsage(cfg["scheduler"] == "rr")
    same = cfg.get("same_prio", False)
    workers = initial = None
    summary = udf = None
    with ExitStack() as stack:
        def start(side):
            processes[side] = stack.enter_context(connect(side, cfg, token, folder, messages))
            # On an exception, detach UFS before waiting for container cleanup.
            if loader[0] is not None:
                stack.callback(loader[0].stdin.close)

        instrument = cfg.get("instrument")
        probes = set()
        if instrument:
            perf_start = stack.enter_context(counters(folder, cfg))
        start("server")
        stats = stack.enter_context((folder / "cgroup_stats.csv").open("w"))
        print("elapsed_s,hw_tasks,lw_tasks,hw_usage_usec,lw_usage_usec", file=stats)
        next_sample = 0
        while len(finished) != 2:
            if "completed" not in seen:
                verify_scheduler(*loader)
            now = time.monotonic()
            require(now < deadline, "Trial exceeded deadline")
            if assigned and "completed" not in seen and now >= next_sample:
                next_sample = now + (0.1 if same else 0.25)
                high, totals = accounting.sample(assigned["hw"], workers)
                tasks = [high, accounting.active_workers if same else read_pids("lw")]
                print(f"{now-assigned_at:.3f}", *map(len, tasks), *totals,
                      sep=",", file=stats, flush=True)
                check_groups(cfg, assigned, tasks)
            try:
                side, data = messages.get(timeout=0.1)
            except queue.Empty:
                continue
            event = data["event"]
            if event == "exit":
                require(processes[side].wait(5) == 0, f"{side} failed. See {folder}/{side}.log")
                finished.add(side)
                continue
            if event == "telemetry":
                require(instrument and side not in probes, "Unexpected telemetry")
                data = data["data"]
                (folder / f"{side}.json").write_text(json.dumps(data) + "\n")
                require(any(0 <= x["s"] < cfg["seconds"] and "error" not in x
                            for x in data["samples"]), f"No {side} telemetry")
                probes.add(side)
                continue
            require(event not in seen, f"Duplicate {event} event")
            seen.add(event)
            if event == "ready":
                print("Server ready, starting client", flush=True)
                start("client")
            elif event == "assigned":
                assigned, assigned_at = data, now
                if same:
                    check_same_prio_assignment(cfg, assigned)
                    workers = assigned["lw"]
                print(f"Assigned {len(data['hw'])} TPC-C and {len(data['lw'])} UDF backends", flush=True)
            elif event == "measure":
                require(assigned, "Measurement began before cgroup assignment")
                if instrument:
                    (folder / "perf_offset_s").write_text(str(time.monotonic() - perf_start))
                high, start_usage = accounting.sample(assigned["hw"], workers)
                require(high == set(assigned["hw"]), "Missing foreground backend at measurement start")
                if same:
                    require(accounting.active_workers == set(workers),
                            "Missing Q17 backend at measurement start")
                processes["server"].stdin.write("measure\n")
                processes["server"].stdin.flush()
            elif event == "measuring":
                initial = data["initial"]
                print(f"Measuring for {cfg['seconds']} seconds", flush=True)
            elif event == "snapshot":
                udf = data
                _, totals = accounting.sample(assigned["hw"], workers)
                cpu = [(end - start) / 1e6 for end, start in zip(totals, start_usage)]
            elif event == "completed":
                # All TPC-C sessions have disconnected. Release UFS before waiting
                # for the low-priority workers and the client's result serialization.
                verify_scheduler(*loader)
                if loader[0] is not None:
                    loader[0].stdin.close()
            elif event == "results":
                dest = folder / "benchbase"
                dest.mkdir()
                for file, text in data["files"].items():
                    require(Path(file).name == file and file.endswith((".summary.json", ".csv")),
                            "Unexpected result filename")
                    (dest / file).write_text(text)
                result, = dest.glob("*.summary.json")
                summary = json.loads(result.read_text())
            elif event != "restored":
                raise RuntimeError(f"Unknown event: {event}")
        require(not instrument or probes == {"server", "client"}, "Missing telemetry")
        require(udf and summary and {"restored", "measuring", "completed"} <= seen,
                "Incomplete experiment")
    check_histograms(folder / "client.log")
    return metrics(summary, udf, cpu, cfg, initial=initial)


def check_histograms(path):
    """BenchBase counts attempts even when PostgreSQL rejects entire transactions."""
    # A failing workload can emit millions of stack-trace lines before the footer.
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 65536))
        tail = stream.read().decode(errors="replace")
    tail = re.sub(r"\x1b\[[0-9;]*m", "", tail).replace("\r\n", "\n")
    # Both histograms include warmup. Expected NewOrder aborts and retries have
    # separate sections and are part of the workload.
    for label in ("Unexpected SQL Errors", "Unknown Status Transactions"):
        headers = list(re.finditer(rf"^{label}:\n", tail, re.MULTILINE))
        if len(headers) != 1:
            raise ValueError(f"Missing or ambiguous BenchBase {label} histogram in {path}")
        body, end, _ = tail[headers[0].end():].partition("\n\n")
        if not end or body.strip() != "<EMPTY>":
            raise ValueError(f"Nonempty or incomplete BenchBase {label} histogram in {path}")


def metrics(summary, udf, cpu, cfg, *, initial=None):
    require(summary["Final State"] == "EXIT" and summary["Benchmark Type"] == "tpcc"
            and int(summary["terminals"]) == cfg["clients"] and summary["Measured Requests"] > 0
            and abs(summary["Elapsed Time (nanoseconds)"] / 1e9 - cfg["seconds"]) < 0.5,
            "Invalid BenchBase summary")
    latency = summary["Latency Distribution"]
    result = {"tpcc_req_s": summary["Throughput (requests/second)"],
              "udf_runs": udf["udf_count"], "udf_runs_s": udf["udf_count"] / udf["elapsed"],
              "hw_cpu_s": cpu[0], "lw_cpu_s": cpu[1]}
    if cfg.get("same_prio"):
        final = udf["final"]
        require(initial and initial.keys() == final.keys() and len(final) == cfg["burns"],
                "Incomplete Q17 worker counters")
        deltas = [end - initial[name] for name, end in final.items()]
        require(min(deltas) >= 0 and sum(deltas) == udf["udf_count"],
                "Inconsistent Q17 worker counters")
        require(min(cpu) > 0, "Missing measured CPU time for a backend cohort")
        result.update(tpcc_cpu_pct=100 * cpu[0] / sum(cpu), udf_cpu_pct=100 * cpu[1] / sum(cpu),
                      udf_min_runs=min(deltas))
    for key, name in (("avg", "Average"), ("p50", "Median"), ("p95", "95th Percentile"),
                      ("p99", "99th Percentile"), ("max", "Maximum")):
        result[key + "_ms"] = latency[name + " Latency (microseconds)"] / 1000
    return result
