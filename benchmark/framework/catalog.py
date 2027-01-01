"""Resolve a named workload or ordered suite locally, before contacting either server."""
from dataclasses import dataclass
from functools import cached_property
import re
import tomllib

from . import BENCHMARK_DIR, schbench, topology

PATH = BENCHMARK_DIR / "benchmarks.toml"
TIMING = ("warmup", "seconds", "repeat")
OPTIONS = ("cpus", "numa", "clients", "burns", "same_prio", *TIMING)


def check_table(name, table, allowed):
    if not isinstance(table, dict):
        raise ValueError(f"{name} must be a TOML table")
    unknown = table.keys() - set(allowed)
    if unknown:
        raise ValueError(f"Unknown settings in {name}: {', '.join(sorted(unknown))}")


def check_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        raise ValueError(f"Invalid benchmark or suite name: {name!r}")


def validate_options(name, values):
    for key, value in values.items():
        if key in ("same_prio", "numa"):
            if type(value) is not bool:
                raise ValueError(f"{name}.{key} must be a boolean")
            continue
        minimum = 0 if key == "burns" else 1
        if type(value) is not int or value < minimum:
            raise ValueError(f"{name}.{key} must be an integer >= {minimum}")
    if values.get("numa") and values.get("cpus") == 1:
        raise ValueError(f"{name}.numa requires at least two CPUs")
    if values.get("same_prio") and values.get("burns") == 0:
        raise ValueError(f"{name}.same_prio requires at least one Q17 worker")


@dataclass(frozen=True)
class Benchmark:
    name: str
    cpus: int
    clients: int
    burns: int
    warmup: int
    seconds: int
    repeat: int
    same_prio: bool = False
    numa: bool = False
    local: bool = False

    @cached_property
    def placement(self):
        return topology.placement(self.cpus, self.numa, local=self.local)

    @property
    def cpu_ids(self):
        return self.placement["cpus"]

    def config(self, scheduler):
        # Keep names, repeat counts and Git details out of baseline matching.
        cfg = dict(scheduler=scheduler, **self.placement,
                   clients=self.clients, burns=self.burns, warmup=self.warmup,
                   seconds=self.seconds, limit=self.warmup + self.seconds + 90)
        # Omit the default to preserve the original mixed-priority scenario keys.
        if self.same_prio:
            cfg["same_prio"] = True
        return cfg


@dataclass(frozen=True)
class Schbench:
    name: str
    calibration: int
    seconds: int
    repeat: int
    footprint_kb: int
    operations: int

    @cached_property
    def cpu_ids(self):
        return schbench.cpus()

    def config(self, scheduler):
        if scheduler not in ("ufs", "eevdf"):
            raise ValueError("schbench supports UFS and EEVDF")
        return dict(workload="schbench", scheduler=scheduler, cpus=self.cpu_ids, weight=100,
                    calibration=self.calibration, seconds=self.seconds,
                    footprint_kb=self.footprint_kb, operations=self.operations,
                    limit=self.calibration + self.seconds + 90)


@dataclass
class Catalog:
    default: str
    benchmarks: dict[str, dict[str, int | str]]
    suites: dict[str, list[str]]

    def select(self, benchmark=None, suite=None, *, local=False, **overrides):
        if benchmark and suite:
            raise ValueError("Select either a benchmark or a suite")
        if suite is not None:
            if suite not in self.suites:
                raise ValueError(f"Unknown suite {suite!r}. Run 'python3 bench.py list'")
            names = self.suites[suite]
        else:
            names = [self.default if benchmark is None else benchmark]
        overrides = {k: v for k, v in overrides.items() if v is not None}
        check_table("overrides", overrides, OPTIONS)
        plan = []
        for name in names:
            if name not in self.benchmarks:
                raise ValueError(f"Unknown benchmark {name!r}. Run 'python3 bench.py list'")
            values = self.benchmarks[name] | overrides
            if values.pop("kind", None) == "schbench":
                check_table("schbench overrides", overrides, ("seconds", "repeat"))
                validate_options(name, values)
                plan.append(Schbench(name, **values))
                continue
            validate_options(name, values)
            values.setdefault("clients", values["cpus"])
            values.setdefault("burns", values["cpus"])
            plan.append(Benchmark(name, local=local, **values))
        return plan


def load():
    with PATH.open("rb") as file:
        data = tomllib.load(file)
    check_table("benchmarks.toml", data, ("defaults", "benchmarks", "suites"))
    defaults = data.get("defaults", {})
    check_table("defaults", defaults, ("benchmark", *TIMING))
    timing = {key: defaults.get(key) for key in TIMING}
    validate_options("defaults", timing)

    benchmarks = data.get("benchmarks")
    if not isinstance(benchmarks, dict) or not benchmarks:
        raise ValueError("Define at least one [benchmarks.NAME] in benchmarks.toml")
    for name, profile in benchmarks.items():
        check_name(name)
        if isinstance(profile, dict) and profile.get("kind") == "schbench":
            required = {"calibration", "footprint_kb", "operations"}
            check_table(name, profile, required | {"kind", "seconds", "repeat"})
            if missing := required - profile.keys():
                raise ValueError(f"{name} requires {', '.join(sorted(missing))}")
            validate_options(name, {k: v for k, v in profile.items() if k != "kind"})
            benchmarks[name] = {k: timing[k] for k in ("repeat", "seconds")} | profile
            continue
        check_table(name, profile, OPTIONS)
        validate_options(name, profile)
        if "cpus" not in profile:
            raise ValueError(f"{name}.cpus is required")
        benchmarks[name] = timing | profile
    default = defaults.get("benchmark", next(iter(benchmarks)))
    check_name(default)
    if default not in benchmarks:
        raise ValueError(f"Unknown default benchmark {default!r}")

    suites = data.get("suites", {})
    if not isinstance(suites, dict):
        raise ValueError("suites must be a TOML table")
    for name, members in suites.items():
        check_name(name)
        if not isinstance(members, list) or not members:
            raise ValueError(f"Suite {name!r} must be a nonempty array of benchmark names")
        for member in members:
            if not isinstance(member, str) or member not in benchmarks:
                raise ValueError(f"Unknown benchmark {member!r} in suite {name!r}")
        if len(set(members)) != len(members):
            raise ValueError(f"Duplicate benchmark in suite {name!r}. Use repeat for repetitions")
    return Catalog(default, benchmarks, suites)
