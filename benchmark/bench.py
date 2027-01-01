"""Benchmark schedulers with TPC-C or schbench and track separate baselines."""
import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys

from framework import analysis, catalog, config, diagnostics, results, runner, study, topology
from framework.server import cpu_mask

SCHEDULERS = ("ufs", "eevdf", "rr")


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="show benchmarks and suites from benchmarks.toml offline")
    check = commands.add_parser("check", help="verify prerequisites without starting a workload")
    run = commands.add_parser("run", help="run a benchmark or an ordered suite")
    for cmd in (check, run):
        selection = cmd.add_mutually_exclusive_group()
        selection.add_argument("benchmark", nargs="?", help="profile name in benchmarks.toml")
        selection.add_argument("--suite", help="ordered suite in benchmarks.toml")
        cmd.add_argument("--scheduler", choices=SCHEDULERS, default="ufs", type=str.lower)
        cmd.add_argument("--cpus", type=int, help="override the physical core count, preserving placement")
        cmd.add_argument("--clients", type=int, help="override TPC-C terminal count")
        cmd.add_argument("--burns", type=int, help="override Q17 worker count")
        cmd.add_argument("--same-prio", action=argparse.BooleanOptionalAction, default=None,
                         help="give Q17 workers the same priority as TPC-C backends")
        cmd.add_argument("--warmup", type=int, help="override warmup seconds")
        cmd.add_argument("--seconds", type=int, help="override measured seconds")
    run.add_argument("--repeat", type=int, help="override trials per benchmark")
    run.add_argument("--label")
    run.add_argument("--revision", help="build UFS from a trusted local Git ref")
    run.add_argument("--instrument", action="store_true", help="collect Linux, database and JVM counters")
    run.add_argument("--dry-run", action="store_true", help="show the resolved plan offline")
    paired = commands.add_parser("study", help="run instrumented, balanced A/A or A/B pairs")
    paired.add_argument("benchmark", nargs="?")
    paired.add_argument("--base", help="trusted local Git ref for A (default HEAD)")
    choice = paired.add_mutually_exclusive_group(required=True)
    choice.add_argument("--candidate", action="append", help="trusted B ref, repeatable")
    choice.add_argument("--calibrate", action="store_true", help="interleave UFS and RR self-pairs")
    choice.add_argument("--resume", help="study ID, restarts an incomplete pair")
    paired.add_argument("--pairs", type=int, help="even pair count per comparison (default 10)")
    paired.add_argument("--seed", type=int)
    paired.add_argument("--dry-run", action="store_true")
    analyze = commands.add_parser("analyze", help="compare pairs and export trial diagnostics offline")
    analyze.add_argument("id", help="completed study ID")
    compare = commands.add_parser("compare")
    compare.add_argument("first")
    compare.add_argument("second", nargs="?")
    compare.add_argument("--against", choices=SCHEDULERS, type=str.lower,
                         help="use this scheduler's saved reference for the same workload")
    baseline = commands.add_parser("baseline").add_subparsers(dest="mode", required=True)
    promote = baseline.add_parser("set")
    promote.add_argument("id")
    promote.add_argument("--reason", required=True)
    baseline.add_parser("history")
    return parser.parse_args()


def show_plan(plan):
    width = max(10, *(len(job.name) for job in plan))
    supported = []
    extra = "  BenchBase CPU IDs" if any(isinstance(j, catalog.Benchmark) and j.local for j in plan) else ""
    if any(isinstance(j, catalog.Benchmark) for j in plan):
        print(f"{'Profile':<{width}}  CPUs  Clients  Burns  Warmup(s)  Measured(s)  Trials  {'CPU IDs':13}  Priority{extra}")
    for job in plan:
        try:
            mask = cpu_mask(job.cpu_ids)
        except topology.InsufficientCPUs as exc:
            print(f"{job.name:<{width}}  SKIPPED — {exc}")
            continue
        supported.append(job)
        if isinstance(job, catalog.Schbench):
            print(f"{job.name}  {len(job.cpu_ids)} logical CPUs ({mask}), background weight 100, "
                  f"-F {job.footprint_kb} -n {job.operations}, {job.calibration}s calibration, "
                  f"{job.seconds}s measurement, {job.repeat} trials")
            continue
        priority = "same" if job.same_prio else "mixed" if job.burns else "standalone"
        client = "  " + cpu_mask(job.placement["client_cpus"]) if job.local else ""
        print(f"{job.name:<{width}}  {job.cpus:4}  {job.clients:7}  {job.burns:5}"
              f"  {job.warmup:9}  {job.seconds:11}  {job.repeat:6}  {mask:13}  {priority}{client}")
    return supported


def select(args):
    definitions = catalog.load()
    if args.action == "list":
        local = config.local_client()
        print(f"Default profile: {definitions.default}")
        show_plan([definitions.select(name, local=local)[0] for name in definitions.benchmarks])
        for name, members in definitions.suites.items():
            print(f"Suite {name}: {', '.join(members)}")
        return []
    overrides = {key: getattr(args, key, None) for key in catalog.OPTIONS}
    plan = definitions.select(args.benchmark, args.suite, **overrides)
    if any(isinstance(j, catalog.Benchmark) for j in plan) and config.local_client():
        plan = definitions.select(args.benchmark, args.suite, local=True, **overrides)
    if any(isinstance(j, catalog.Schbench) for j in plan):
        if args.scheduler == "rr" or getattr(args, "instrument", False):
            raise ValueError("schbench supports UFS and EEVDF without database instrumentation")
    if getattr(args, "revision", None) and args.scheduler != "ufs":
        raise ValueError("--revision is only available for UFS")
    if args.action == "run" and args.label and not re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", args.label):
        raise ValueError("Use a simple label of at most 60 characters")
    print(f"Scheduler: {args.scheduler.upper()}")
    if getattr(args, "revision", None):
        args.revision = study.revision(args.revision)
        print(f"UFS revision: {args.revision[0]}")
    supported = show_plan(plan)
    args.skipped = len(plan) - len(supported)
    return supported


def interrupt(signum, frame):
    raise KeyboardInterrupt


def main():
    args = arguments()
    if args.action == "analyze":
        rows, summary = analysis.analyze(args.id, export=True)
        analysis.display(summary)
        folder = study.directory(args.id)
        data = [diagnostics.inspect_trial(row) for row in rows]
        analysis.write_rows(folder / "diagnostics.csv", data)
        diagnostics.display(data)
        print(f"Study results in {folder}")
        return
    if args.action == "compare":
        return results.compare(args.first, args.second, args.against)
    if args.action == "baseline" and args.mode == "history":
        print(json.dumps(results.baselines(), indent=2))
        return
    if args.action == "study" and args.dry_run:
        return study.run(args)
    if args.action not in ("baseline", "study"):
        plan = select(args)
        if not plan or (args.action == "run" and args.dry_run):
            return
    # The lock lives outside the repository so a second checkout cannot overlap.
    with open(f"/tmp/ufs-bench-{os.getuid()}.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another UFS runner holds the server lock") from None
        if args.action == "study":
            return study.run(args)
        if args.action == "baseline":
            return results.promote(args.id, args.reason)
        completed = {}
        for job in plan:
            print(f"Checking {job.name}", flush=True)
            cfg = job.config(args.scheduler)
            cfg.update(runner.check(cfg))
            print(results.scenario(cfg), flush=True)
            if args.action == "run":
                label = args.label or args.scheduler
                completed[job.name] = results.experiment(
                    cfg, job.repeat, label, benchmark=job.name, suite=args.suite,
                    instrument=args.instrument, revision=args.revision)
            print(f"{job.name}  {'PASSED' if args.action == 'run' else 'READY'}")
        if args.suite:
            print(f"Completed suite {args.suite} — {len(plan)} successful, {args.skipped} skipped")
            for name, identifier in completed.items():
                print(f"{name}  {identifier}")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("Experiment interrupted")
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as err:
        sys.exit(f"Error: {err}")
