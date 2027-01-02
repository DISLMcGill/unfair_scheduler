"""Append-only experiment records, and explicit per-configuration promotions."""
from contextlib import ExitStack
import csv
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import statistics
import subprocess
from tempfile import TemporaryDirectory

from . import BENCHMARK_DIR, runner, schbench

ROOT = BENCHMARK_DIR / "results"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def workload_config(cfg):
    return {k: v for k, v in cfg.items() if k not in ("scheduler", "rr")}


def scenario(cfg, scheduler=None):
    scheduler = scheduler or cfg.get("scheduler", "ufs")
    prefix = "" if scheduler == "ufs" else f"{scheduler}_"
    if "client_cpus" in cfg:
        prefix += "local_"
    if cfg.get("same_prio"):
        prefix += "same_prio_"
    signature = hashlib.sha256(json.dumps(workload_config(cfg), sort_keys=True).encode()).hexdigest()[:16]
    if cfg.get("workload") == "schbench":
        return f"{prefix}schbench_{len(cfg['cpus'])}cpu_{cfg['seconds']}s_{signature}"
    return (f"{prefix}{len(cfg['cpus'])}cpu_{cfg['clients']}tpcc_{cfg['burns']}udf_"
            f"{cfg['warmup']}w_{cfg['seconds']}s_{signature}")


def aggregate(rows):
    summary = {}
    for key in rows[0]:
        values = [row[key] for row in rows]
        summary[key] = dict(median=statistics.median(values), min=min(values), max=max(values),
                            stdev=statistics.stdev(values) if len(values) > 1 else None)
    return summary


def describe(summary):
    print(f"{'Metric':16}{'Median':>12}{'Min':>12}{'Max':>12}{'Std dev':>12}")
    for name, row in summary.items():
        sd = "-" if row["stdev"] is None else f"{row['stdev']:.3f}"
        print(f"{name:16}{row['median']:12.3f}{row['min']:12.3f}{row['max']:12.3f}{sd:>12}")


def experiment(cfg, repeat, label, *, benchmark=None, suite=None, instrument=False,
               revision=None, study=None, quiet=False):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    identifier = f"{stamp}_{label}_{secrets.token_hex(3)}"
    folder = ROOT / "experiments" / identifier
    folder.mkdir(parents=True)
    metadata = dict(id=identifier, scenario=scenario(cfg), config=cfg, repeat=repeat,
                    benchmark=benchmark, suite=suite,
                    started=now(), status="running", trials=[])
    if instrument:
        metadata["instrumented"] = True
    if study:
        metadata["study"] = study
    print(f"Experiment {identifier}", flush=True)
    save(folder / "metadata.json", metadata)
    try:
        metadata["commit"] = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=runner.REPO, text=True).strip()
        metadata["branch"] = subprocess.check_output(
            ["git", "branch", "--show-current"], cwd=runner.REPO, text=True).strip() or None
        if revision is not None:
            metadata["runner_commit"] = metadata["commit"]
            metadata["commit"], metadata["branch"] = revision
        with ExitStack() as stack:
            build_dir = None
            if cfg["scheduler"] == "ufs":
                build_dir = Path(stack.enter_context(TemporaryDirectory(dir=folder)))
                metadata["loader_sha256"] = runner.build(
                    folder, build_dir, metadata["commit"], snapshot=revision is not None)
                metadata["scheduler_dirty"] = (folder / "scheduler.patch").exists()
            save(folder / "metadata.json", metadata)
            for i in range(repeat):
                print(f"Trial {i+1}/{repeat}", flush=True)
                token = "ufs_" + secrets.token_hex(8)
                sub = folder / f"run_{i+1:03}"
                trial_cfg = cfg | {"instrument": True} if instrument else cfg
                row = runner.trial(sub, trial_cfg, token, build_dir)
                if cfg.get("workload") == "schbench":
                    print(f"{row['schbench_req_s']:.2f} req/s, p99.9 wakeup {row['wake_p999_us']} µs, "
                          f"request {row['request_p999_us']} µs", flush=True)
                else:
                    print(f"{row['tpcc_req_s']:.1f} req/s, p99 {row['p99_ms']:.3f} ms, "
                          f"{row['udf_runs']} UDF completions", flush=True)
                save(sub / "summary.json", row)
                metadata["trials"].append(row)
                save(folder / "metadata.json", metadata)
        rows = metadata["trials"]
        metadata["summary"] = aggregate(rows)
        with (folder / "summary.csv").open("w", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
        metadata["status"] = "valid"
    except BaseException as exc:
        metadata["status"] = "invalid"
        metadata["error"] = repr(exc)
        raise
    finally:
        metadata["ended"] = now()
        save(folder / "metadata.json", metadata)
        index = ROOT / "history.csv"
        with index.open("a", newline="") as log:
            writer = csv.writer(log)
            if log.tell() == 0:
                writer.writerow(["id", "scenario", "status", "completed", "commit", "median_req_s"])
            rate = "schbench_req_s" if cfg.get("workload") == "schbench" else "tpcc_req_s"
            writer.writerow([identifier, metadata["scenario"], metadata["status"],
                             len(metadata["trials"]), metadata.get("commit"),
                             metadata.get("summary", {}).get(rate, {}).get("median")])
    if not quiet:
        describe(metadata["summary"])
    return identifier


def record(identifier):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", identifier):
        raise ValueError("Expected an experiment ID")
    data = json.loads((ROOT / "experiments" / identifier / "metadata.json").read_text())
    if data["status"] != "valid" or len(data["trials"]) != data["repeat"]:
        raise ValueError(f"{identifier} has incomplete or invalid trials")
    # Check the per-trial logs before comparing or promoting a result.
    rows = []
    for i in range(1, data["repeat"] + 1):
        folder = ROOT / "experiments" / identifier / f"run_{i:03}"
        cfg = data["config"]
        if cfg.get("workload") == "schbench":
            ops = runner.OPS_NAMES if cfg["scheduler"] == "ufs" else ("disabled",)
            rows.append(schbench.read_trial(folder, cfg, ops))
            # Older results lack some percentiles. The raw report has them.
            if not data["trials"][i - 1].items() <= rows[-1].items():
                raise ValueError(f"schbench raw results disagree with {identifier}")
        else:
            runner.check_histograms(folder / "client.log")
    if data["config"].get("workload") == "schbench":
        data["summary"] = aggregate(rows)
    return data


def baselines():
    path = ROOT / "baselines.json"
    return json.loads(path.read_text()) if path.exists() else {}


def promote(identifier, reason):
    data = record(identifier)
    if data["config"].get("same_prio") and any(
            row.get("udf_min_runs", 0) <= 0 for row in data["trials"]):
        raise ValueError("Same-priority reference requires progress from every Q17 worker")
    registry = baselines()
    history = registry.setdefault(data["scenario"], [])
    if history and history[-1]["id"] == identifier:
        raise ValueError("Already the current baseline")
    history.append(dict(id=identifier, time=now(), reason=reason))
    save(ROOT / "baselines.json", registry)
    print(f"Current baseline for {data['scenario']}: {identifier}")


def compare(first, second=None, against=None):
    if second and against:
        raise ValueError("Choose a reference ID or --against, not both")
    candidate = record(second or first)
    cfg = candidate["config"]
    if second:
        ids = [first]
    else:
        key = scenario(cfg, against)
        history = baselines().get(key)
        if not history:
            raise ValueError(f"No matching baseline for {key}. Supply an explicit reference ID")
        ids = [history[-1]["id"]]
        if not against and history[0]["id"] != ids[0]:
            ids.append(history[0]["id"])
    for identifier in ids:
        reference = record(identifier)
        ref = reference["config"]
        sched = cfg.get("scheduler", "ufs")
        ref_sched = ref.get("scheduler", "ufs")
        if (workload_config(ref) != workload_config(cfg)
                or (sched == ref_sched == "rr" and ref["rr"] != cfg["rr"])):
            raise ValueError("Workload or environment differs. Refusing to compare")
        print(f"Reference {ref_sched.upper()} {identifier}  Candidate {sched.upper()} {candidate['id']}")
        print(f"{'Metric':16}{'Reference':>12}{'Candidate':>12}{'Change':>12}")
        for key, row in reference["summary"].items():
            old = row["median"]
            new = candidate["summary"][key]["median"]
            change = f"{new/old-1:+.2%}" if old else "n/a"
            print(f"{key:16}{old:12.3f}{new:12.3f}{change:>12}")
