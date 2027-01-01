"""Balanced, reproducible pairs of committed schedulers on one unchanged profile."""
from datetime import datetime, timezone
import json
import random
import secrets
import subprocess

from . import catalog, config, results, runner, topology


def revision(ref):
    # Use trusted local refs only. No checkout, reset or branch mutation.
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", ref + "^{commit}"],
        cwd=runner.REPO, text=True).strip()
    return [commit, ref]


def design(base, candidates, pairs, seed):
    if pairs < 2 or pairs % 2:
        raise ValueError("Choose an even number of pairs >= 2 for balanced order")
    rng = random.Random(seed)
    arms = [("ufs", b) for b in candidates] if candidates else [("ufs", base), ("rr", base)]
    orders = []
    for _ in arms:
        order = ["AB", "BA"] * (pairs // 2)
        rng.shuffle(order)
        orders.append(order)
    schedule = []
    for block in range(pairs):
        for i in rng.sample(range(len(arms)), len(arms)):
            scheduler, other = arms[i]
            schedule.append(dict(block=block + 1, scheduler=scheduler, A=base, B=other,
                                 order=orders[i][block], ids={}))
    return schedule


def directory(name):
    catalog.check_name(name)
    return results.ROOT / "studies" / name


def load(name):
    plan = json.loads((directory(name) / "plan.json").read_text())
    if plan["id"] != name:
        raise ValueError("Wrong study ID in plan")
    return plan


def run(args):
    if args.resume:
        plan = load(args.resume)
        if (args.benchmark or args.candidate or args.calibrate or args.base
                or args.seed is not None or args.pairs is not None):
            raise ValueError("Resume uses only the stored plan")
    profile = plan["profile"] if args.resume else args.benchmark
    definitions = catalog.load()
    if definitions.benchmarks.get(profile or definitions.default, {}).get("kind") == "schbench":
        raise ValueError("Paired database studies do not support schbench. Use run schbench --revision REF")
    job, = definitions.select(profile, local=config.local_client())
    # Check capacity before resolving Git refs or writing a plan.
    try:
        placement = job.placement
    except topology.InsufficientCPUs as exc:
        print(f"{job.name}  SKIPPED — {exc}")
        return
    if not args.resume:
        base = revision(args.base or "HEAD")
        candidates = [revision(ref) for ref in args.candidate or []]
        if len(set(x[0] for x in candidates)) != len(candidates) or any(
                x[0] == base[0] for x in candidates):
            raise ValueError("Use distinct candidate commits or --calibrate")
        if not candidates and not args.calibrate:
            raise ValueError("Specify --calibrate or --candidate")
        seed = args.seed if args.seed is not None else secrets.randbits(32)
        pairs = args.pairs if args.pairs is not None else 10
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        plan = dict(id=f"{stamp}_{secrets.token_hex(3)}", seed=seed, profile=job.name,
                    harness=revision("HEAD")[0], calibration=not candidates,
                    pairs=design(base, candidates, pairs, seed), configs={}, abandoned=[])
        if job.local:
            plan["placement"] = placement
    elif plan.get("placement") != (placement if job.local else None):
        raise ValueError("Client mode or CPU placement changed since the study started")
    if args.dry_run:
        print(json.dumps(plan, indent=2))
        return
    root = directory(plan["id"])
    path = root / "plan.json"
    if plan["harness"] != revision("HEAD")[0]:
        raise ValueError("Study runner revision changed")
    if not args.resume:
        root.mkdir(parents=True)
        results.save(path, plan)
    print(f"Study {plan['id']}  seed {plan['seed']}", flush=True)
    for mode in sorted({p["scheduler"] for p in plan["pairs"]}):
        check_environment(plan, job, mode)
    results.save(path, plan)
    execute(plan, path)
    print(f"Completed study {plan['id']}", flush=True)


def check_environment(plan, job, mode):
    cfg = job.config(mode)
    cfg.update(runner.check(cfg))
    if plan["configs"].setdefault(mode, cfg) != cfg:
        raise ValueError("Study environment changed")
    if len({results.scenario(c, "ufs") for c in plan["configs"].values()}) != 1:
        raise ValueError("Scheduler workloads differ")


def label(name, index, mode, arm):
    return f"{name}_{index:03d}_{mode}_{arm}"


def execute(plan, path):
    for index, pair in enumerate(plan["pairs"], 1):
        ids = pair["ids"]
        if len(ids) == 2:
            continue
        if ids:
            # Never complete an old pair with a trial from a different time window.
            plan["abandoned"].append(dict(pair=index, ids=dict(ids)))
            ids.clear()
            results.save(path, plan)
        mode = pair["scheduler"]
        for arm in pair["order"]:
            runner.require(plan["harness"] == revision("HEAD")[0], "Study runner revision changed")
            print(f"Pair {index}/{len(plan['pairs'])} {mode} {pair['order']} {arm} "
                  f"{pair[arm][0][:9]}", flush=True)
            tag = label(plan["id"], index, mode, arm)
            ids[arm] = results.experiment(
                plan["configs"][mode], 1, tag, benchmark=plan["profile"],
                revision=pair[arm], study=plan["id"], instrument=True, quiet=True)
            results.save(path, plan)
