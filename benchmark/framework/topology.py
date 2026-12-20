"""Discover physical cores available to the benchmark on the database host."""
from itertools import combinations
import os
from pathlib import Path

SYSTEM = Path("/sys/devices/system")
CGROUP = Path("/sys/fs/cgroup/parent")


class InsufficientCPUs(RuntimeError):
    """A valid profile cannot be placed on the available physical cores."""


def cpu_list(path):
    """Read Linux CPU lists such as 0-3,8,11-12. Memory-only nodes have empty lists."""
    spec = path.read_text().strip()
    cpus = set()
    if not spec:
        return cpus
    for item in spec.split(","):
        first, separator, last = item.partition("-")
        start, end = int(first), int(last if separator else first)
        if start > end:
            raise ValueError(f"Invalid CPU range in {path}: {item}")
        cpus.update(range(start, end + 1))
    return cpus


def discover():
    """Map each NUMA node to the lowest eligible thread of each physical core."""
    available = cpu_list(SYSTEM / "cpu/online") & os.sched_getaffinity(0)
    # Listing and previewing workloads can precede cgroup initialization.
    effective = CGROUP / "cpuset.cpus.effective"
    if effective.exists():
        available &= cpu_list(effective)

    nodes = {}
    directories = list((SYSTEM / "node").glob("node[0-9]*"))
    for path in directories:
        node = int(path.name.removeprefix("node"))
        for cpu in cpu_list(path / "cpulist") & available:
            if cpu in nodes:
                raise RuntimeError(f"CPU {cpu} belongs to multiple NUMA nodes")
            nodes[cpu] = node
    if directories and nodes.keys() != available:
        raise RuntimeError("Incomplete NUMA topology for the allowed CPUs")

    # Sibling IDs are global, whereas core IDs may repeat on other sockets.
    cores = {}
    seen = set()
    for cpu in sorted(available):
        if cpu in seen:
            continue
        siblings = cpu_list(SYSTEM / f"cpu/cpu{cpu}/topology/thread_siblings_list")
        if cpu not in siblings or siblings & seen:
            raise RuntimeError(f"Inconsistent thread siblings for CPU {cpu}")
        seen.update(siblings)
        # A kernel built without NUMA support has no node directories.
        cores.setdefault(nodes.get(cpu, 0), []).append(cpu)
    return cores


def select(count, numa=False):
    """Place one profile without silently shrinking it or changing its locality."""
    return placement(count, numa)["cpus"]


def placement(count, numa=False, *, local=False):
    """Use one topology snapshot so no SMT sibling can appear on the other side."""
    nodes = sorted(discover().items())
    cpus = _select(nodes, count, numa)
    if not local:
        return {"cpus": cpus}
    available = {cpu for _, cores in nodes for cpu in cores}
    client = sorted(available.difference(cpus))
    if not client:
        raise InsufficientCPUs(
            f"local BenchBase needs a spare physical core in addition to the {count} database cores")
    return {"cpus": cpus, "client_cpus": client}


def _select(nodes, count, numa):
    if not numa:
        for _, cpus in nodes:
            if len(cpus) >= count:
                return cpus[:count]
        largest = max((len(cpus) for _, cpus in nodes), default=0)
        raise InsufficientCPUs(
            f"requires {count} physical cores on one NUMA node, at most {largest} available")

    if count < 2:
        raise ValueError("A two-node benchmark requires at least two CPUs")
    small = count // 2
    large = count - small
    for (_, first), (_, second) in combinations(nodes, 2):
        if len(first) >= large and len(second) >= small:
            return sorted(first[:large] + second[:small])
        if len(first) >= small and len(second) >= large:
            return sorted(first[:small] + second[:large])
    sizes = ", ".join(f"node {node} = {len(cpus)}" for node, cpus in nodes)
    raise InsufficientCPUs(
        f"requires {count} physical cores across two NUMA nodes ({large}+{small}), "
        f"available cores: {sizes or 'none'}")
