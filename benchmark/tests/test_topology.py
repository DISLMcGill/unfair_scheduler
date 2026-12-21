"""Synthetic Linux topologies for portable benchmark placement."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from framework import topology


class TopologyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(topology, "SYSTEM", root))
        self.enterContext(patch.object(topology, "CGROUP", root / "parent"))
        self.affinity = self.enterContext(patch.object(topology.os, "sched_getaffinity",
                                                       return_value=set(range(128))))

    def write(self, name, content):
        path = topology.SYSTEM / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content + "\n")

    def cpus(self, online, *groups):
        self.write("cpu/online", online)
        for group in groups:
            for cpu in group:
                self.write(f"cpu/cpu{cpu}/topology/thread_siblings_list",
                           ",".join(map(str, group)))

    def test_allowed_online_threads_only(self):
        self.cpus("0-2,4-7", (0, 4), (1, 5), (2, 6), (3, 7))
        self.write("node/node2/cpulist", "0-3,4-7")
        self.write("node/node3/cpulist", "")
        self.write("parent/cpuset.cpus.effective", "1-7")
        self.affinity.return_value = {0, 2, 3, 4, 5, 6, 7}
        self.assertEqual(topology.discover(), {2: [2, 4, 5, 7]})
        with self.assertRaisesRegex(topology.InsufficientCPUs, "4 available"):
            topology.select(5)

    def test_no_numa_interface_or_parent_cgroup(self):
        self.cpus("0,8,16,24", (0, 16), (8, 24))
        self.assertEqual(topology.select(2), [0, 8])
        with self.assertRaisesRegex(topology.InsufficientCPUs, "two NUMA nodes"):
            topology.select(2, numa=True)

    def test_local_and_cross_node_on_contiguous_nodes(self):
        self.cpus("0-15", *((cpu, cpu + 8) for cpu in range(8)))
        self.write("node/node1/cpulist", "0-3,8-11")
        self.write("node/node7/cpulist", "4-7,12-15")
        self.assertEqual(topology.select(4), [0, 1, 2, 3])
        self.assertEqual(topology.select(4, numa=True), [0, 1, 4, 5])
        self.assertEqual(topology.select(5, numa=True), [0, 1, 2, 4, 5])
        with self.assertRaisesRegex(topology.InsufficientCPUs, "one NUMA node"):
            topology.select(5)

    def test_selects_first_pair_with_capacity(self):
        nodes = {17: [0, 3, 5], 2: [1], 10: [6, 8]}
        with patch.object(topology, "discover", return_value=nodes):
            self.assertEqual(topology.select(1), [1])
            self.assertEqual(topology.select(2), [6, 8])
            self.assertEqual(topology.select(5, numa=True), [0, 3, 5, 6, 8])
            with self.assertRaisesRegex(topology.InsufficientCPUs, "3\\+3"):
                topology.select(6, numa=True)

    def test_local_client_only_uses_spare_physical_cores(self):
        self.cpus("0-15", *((cpu, cpu + 8) for cpu in range(8)))
        self.write("node/node0/cpulist", "0-3,8-11")
        self.write("node/node1/cpulist", "4-7,12-15")
        self.assertEqual(topology.placement(4, local=True),
                         dict(cpus=[0, 1, 2, 3], client_cpus=[4, 5, 6, 7]))
        self.assertEqual(topology.placement(4, numa=True, local=True),
                         dict(cpus=[0, 1, 4, 5], client_cpus=[2, 3, 6, 7]))
        self.assertEqual(topology.placement(8, numa=True), dict(cpus=list(range(8))))
        with self.assertRaisesRegex(topology.InsufficientCPUs, "spare physical core"):
            topology.placement(8, numa=True, local=True)

    def test_malformed_topology_is_an_error(self):
        self.cpus("0-1", (0,), (1,))
        self.write("node/node0/cpulist", "0")
        with self.assertRaisesRegex(RuntimeError, "Incomplete NUMA topology"):
            topology.select(1)
        self.write("node/node7/cpulist", "0,1")
        with self.assertRaisesRegex(RuntimeError, "multiple NUMA nodes"):
            topology.select(1)
        self.write("node/node7/cpulist", "1")
        self.write("cpu/cpu0/topology/thread_siblings_list", "1")
        with self.assertRaisesRegex(RuntimeError, "Inconsistent thread siblings"):
            topology.select(1)
