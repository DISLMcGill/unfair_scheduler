"""Offline inference over complete, preassigned pairs. Positive changes mean B > A."""
import csv
import json
import math
import statistics as stats
from collections import defaultdict

from . import power, results, study


def effect(log_ratios):
    """Distribution-free two-sided sign interval for the median paired ratio."""
    xs = sorted(log_ratios)
    n = len(xs)
    tail = 0
    k = 0
    while k < n // 2:
        mass = math.comb(n, k)
        if 40 * (tail + mass) > 2**n:
            break
        tail += mass
        k += 1

    def pct(x):
        return 100 * math.expm1(x)

    return dict(median_pct=pct(stats.median(xs)), lower_pct=pct(xs[k - 1]) if k else None,
                upper_pct=pct(xs[-k]) if k else None, coverage=1 - 2*tail/2**n,
                sd_log=stats.stdev(xs) if n > 1 else None)


def planning(sd_log):
    """Approximate two-sided paired mean test, 5% alpha and 80% power."""
    if sd_log is None:
        return {}
    normal = stats.NormalDist()
    z = normal.inv_cdf(.975) + normal.inv_cdf(.8)
    return {f"{p}%": max(2, math.ceil((z*sd_log / math.log1p(p/100))**2))
            for p in (1, 3, 5)}


def assess(pairs):
    """Use every completed pair. Flag imbalance rather than censoring slow trials."""
    flat = [row for pair in pairs for row in pair]
    effects = {k: effect([math.log(b[k]/a[k]) for a, b in pairs])
               for k in ("tpcc_req_s", "p95_ms", "p99_ms")}
    shared = "udf_min_runs" in flat[0]
    if shared and all(r["udf_runs_s"] > 0 for r in flat):
        effects["udf_runs_s"] = effect([math.log(b["udf_runs_s"]/a["udf_runs_s"])
                                       for a, b in pairs])
    t, p = effects["tpcc_req_s"], effects["p95_ms"]
    vacuum = sum(int(b["vacuum"]) - int(a["vacuum"]) for a, b in pairs)
    if any(row["burns"] and (row["udf_runs"] == 0 or row.get("udf_min_runs") == 0)
           for row in flat):
        outcome = "no background progress"
    elif any(row["throttled"] for row in flat) or abs(vacuum) >= max(2, len(pairs) / 3):
        outcome = "environmentally confounded"
    elif shared:
        # A TPC-C win alone cannot decide a same-priority comparison.
        outcome = "review both workloads"
    elif t["lower_pct"] is None:
        outcome = "inconclusive"
    elif t["lower_pct"] > 0 and p["upper_pct"] <= 0:
        outcome = "improvement"
    elif t["upper_pct"] < 0 or p["lower_pct"] > 0:
        outcome = "regression"
    else:
        outcome = "inconclusive"
    return dict(pairs=len(pairs), outcome=outcome, effects=effects,
                extra_vacuum_trials_B=vacuum, mean_test_pairs=planning(t["sd_log"]))


def verified(plan, pair, arm):
    """Refuse cross-study, mismatched and partial records."""
    name = pair["ids"][arm]
    record = results.record(name)
    if (record["id"] != name or record.get("study") != plan["id"]
            or record["config"] != plan["configs"][pair["scheduler"]]
            or record.get("commit") != pair[arm][0] or record.get("scheduler_dirty")
            or record.get("runner_commit") != plan["harness"] or record["repeat"] != 1
            or not record.get("instrumented")):
        raise ValueError(f"{name} does not match the stored plan")
    return record


def measurements(record):
    path = results.ROOT / "experiments" / record["id"] / "run_001"
    data = json.loads((path / "server.json").read_text())
    seconds = record["config"]["seconds"]
    db = [s for s in data["postgres"] if 0 <= s["s"] < seconds]
    samples = [s for s in data["samples"] if 0 <= s["s"] < seconds and "error" not in s]
    if not db or not samples:
        raise ValueError(f"No measured samples for {record['id']}")
    sensors = [k for k in ("core_throttles", "pkg_throttles")
               if samples[0][k] and len(samples[0][k]) == len(samples[-1][k])]
    thermal = any(sum(samples[-1][k]) > sum(samples[0][k]) for k in sensors) if sensors else None
    vacuum = any(row["vacuum"] or row["autovacuum"] for row in db)
    counters = {}
    for line in (path / "server.log").read_text().splitlines():
        if line.startswith("{"):
            event = json.loads(line)
            for name in ("initial", "final"):
                if name in event:
                    counters[name] = event[name]
    deltas = [end - counters["initial"][name] for name, end in counters["final"].items()]
    if len(deltas) != record["config"]["burns"] or sum(deltas) != record["trials"][0]["udf_runs"]:
        raise ValueError(f"Inconsistent worker counters for {record['id']}")
    return dict(record["trials"][0], experiment=record["id"], commit=record["commit"],
                scheduler=record["config"]["scheduler"], burns=record["config"]["burns"],
                min_worker_runs=min(deltas, default=None), vacuum=vacuum, throttled=thermal)


def repeatability(rows):
    """Use actual execution order, independent of the randomized A/B labels."""
    if not rows or len(rows) % 2:
        raise ValueError("Expected complete calibration pairs")
    pairs = list(zip(rows[::2], rows[1::2]))
    if (len({(r["commit"], r["scheduler"]) for r in rows}) != 1
            or any(a["pair"] != b["pair"] or {a["arm"], b["arm"]} != {"A", "B"}
                   for a, b in pairs)):
        raise ValueError("Calibration pairs must use identical code and scheduler")
    metrics = {}
    for key in ("tpcc_req_s", "p95_ms", "p99_ms"):
        xs = [r[key] for r in rows]
        shifts = [math.log(b[key]/a[key]) for a, b in pairs]
        metrics[key] = dict(cv_pct=100 * stats.stdev(xs) / stats.mean(xs),
                            absolute_log_gap_pct=100 * stats.median(map(abs, shifts)),
                            second_vs_first=effect(shifts))
        if key == "tpcc_req_s":
            estimates = power.plan(shifts)
    return dict(metrics=metrics, sign_test_pairs=estimates)


def warnings(report):
    """Flag self-comparison surprises. Never suppress a measurement or change a decision."""
    flags = []
    for metric, effect in report["effects"].items():
        if effect["lower_pct"] is not None and (effect["lower_pct"] > 0 or effect["upper_pct"] < 0):
            flags.append(f"{metric} sign interval excludes zero for identical code")
    shift = report["repeatability"]["metrics"]["tpcc_req_s"]["second_vs_first"]
    if abs(shift["median_pct"]) >= 1:
        flags.append("Median chronological throughput drift reaches 1% in magnitude")
    return flags


def analyze(name, *, export=False, partial=False):
    plan = study.load(name)
    pairs = defaultdict(list)
    rows = []
    used = set()
    for i, pair in enumerate(plan["pairs"], 1):
        if len(pair["ids"]) != 2:
            if partial:
                continue
            raise ValueError("Incomplete study. Resume before drawing conclusions.")
        if used.intersection(pair["ids"].values()) or len(set(pair["ids"].values())) != 2:
            raise ValueError("Repeated experiment in study")
        for arm in "AB":
            tag = study.label(name, i, pair["scheduler"], arm)
            if f"_{tag}_" not in pair["ids"][arm]:
                raise ValueError(f"Experiment not assigned to pair {i} arm {arm}")
        used.update(pair["ids"].values())
        data = {a: measurements(verified(plan, pair, a)) for a in "AB"}
        key = pair["scheduler"] if plan["calibration"] else pair["B"][1]
        pairs[key].append((data["A"], data["B"]))
        for a in pair["order"]:
            rows.append(dict(pair=i, block=pair["block"], comparison=key, arm=a, **data[a]))
    summary = {}
    for key, comparisons in pairs.items():
        report = assess(comparisons)
        group = [row for row in rows if row["comparison"] == key]
        metrics = ("tpcc_req_s", "p95_ms", "p99_ms", "udf_runs")
        if "udf_min_runs" in comparisons[0][0]:
            metrics += ("udf_runs_s", "udf_min_runs", "tpcc_cpu_pct", "udf_cpu_pct")
        report["arms"] = {a: results.aggregate([
            {k: pair[j][k] for k in metrics}
            for pair in comparisons]) for j, a in enumerate("AB")}
        if plan["calibration"]:
            if report["outcome"] != "no background progress":
                report["outcome"] = "self-comparison"
            samples = [row for pair in comparisons for row in pair]
            report["calibration"] = results.aggregate([
                {k: row[k] for k in metrics}
                for row in samples])
            noise = repeatability(group)
            report["repeatability"] = noise
            report["cv_pct"] = noise["metrics"]["tpcc_req_s"]["cv_pct"]
            report["calibration_warnings"] = warnings(report)
        summary[key] = report
    if export:
        if partial:
            raise ValueError("Only export complete studies")
        folder = study.directory(name)
        results.save(folder / "analysis.json", summary)
        write_rows(folder / "trials.csv", rows)
    return rows, summary


def write_rows(path, rows):
    with path.open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def display(summary):
    for key, report in summary.items():
        print(f"{key}  {report['pairs']} pairs  {report['outcome']}")
        for metric, x in report["effects"].items():
            bounds = ("too few pairs" if x["lower_pct"] is None else
                      f"{100*x['coverage']:.1f}% CI [{x['lower_pct']:+.2f}, {x['upper_pct']:+.2f}]%")
            print(f"  {metric:<12} {x['median_pct']:+.2f}%  {bounds}")
        for label, metrics in report["arms"].items():
            if "calibration" not in report:
                show_medians(label, metrics)
        if "calibration" in report:
            show_medians("A+B", report["calibration"])
            noise = report["repeatability"]
            for message in report.get("calibration_warnings", []):
                print(f"  WARNING  {message}")
            if report.get("calibration_warnings"):
                print("  Check timing and environment. Require independent confirmation of small gains.")
            print("  Identical code in chronological order")
            for metric, m in noise["metrics"].items():
                print(f"  {metric:<12} CV {m['cv_pct']:.2f}%  "
                      f"median absolute log gap {m['absolute_log_gap_pct']:.2f}%  "
                      f"second vs first {m['second_vs_first']['median_pct']:+.2f}%")
            print("  Estimated pairs for 80% power, throughput only")
            for gain, est in noise["sign_test_pairs"].items():
                print(f"    +{gain}%    sign {est['pairs'] or 'unresolved'}    "
                      f"DKW {est['conservative_pairs'] or 'unresolved'}    "
                      f"small-gap bound {est['sufficient_pairs'] or 'unresolved'}")
            print("  Assumes stable independent pairs. Unresolved means no budget up to "
                  "1,000 pairs. Small samples can give optimistic estimates.")
        if "calibration" not in report:
            print("  Approximate mean-test pair counts", report["mean_test_pairs"])


def show_medians(label, metrics):
    print(f"  {label} medians  {metrics['tpcc_req_s']['median']:.1f} req/s  "
          f"p95 {metrics['p95_ms']['median']:.3f} ms  p99 {metrics['p99_ms']['median']:.3f} ms  "
          f"Q17 {metrics['udf_runs']['median']:.1f}")
    if "udf_min_runs" in metrics:
        print(f"  Q17 {metrics['udf_runs_s']['median']:.2f}/s  "
              f"minimum per worker {metrics['udf_min_runs']['min']}  "
              f"CPU TPC-C {metrics['tpcc_cpu_pct']['median']:.2f}%  "
              f"Q17 {metrics['udf_cpu_pct']['median']:.2f}%")
