"""Offline CPU and progress checks for same-priority trials."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from benchmark import runner


class SharedAccountingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(scheduler="ufs", clients=2, burns=3, cpus=[0, 2], seconds=30,
                        same_prio=True, server={"weights": {"hw": 10000, "lw": 1}})
        self.assigned = dict(hw=[10, 11], lw=[21, 22, 23], tpcc_policy="SCHED_OTHER",
                             udf_policy="SCHED_OTHER", tpcc_priority=0, udf_priority=0)

    def test_per_pid_usage_preserves_exiting_clients_without_cross_counting(self):
        for rr in (True, False):
            accounting = runner.CpuUsage(rr)
            samples = ["10000 0 1", "20000 0 1", "30000 0 1", "40000 0 1", "50000 0 1",
                       FileNotFoundError(), "35000 0 1", "35000 0 1", "45000 0 1", "55000 0 1"]
            with patch.object(runner, "read", side_effect=samples), \
                    patch.object(runner, "usage") as cgroup:
                args = self.assigned["hw"], self.assigned["lw"]
                self.assertEqual(accounting.sample(*args), ({10, 11}, [30, 120]))
                self.assertEqual(accounting.sample(*args), ({11}, [45, 135]))
                self.assertEqual(accounting.active_workers, {21, 22, 23})
                cgroup.assert_not_called()

    def test_cohorts_must_be_disjoint_and_match_policy(self):
        runner.check_same_prio_assignment(self.cfg, self.assigned)
        for changes in (dict(hw=[10, 10]), dict(lw=[11, 22, 23]), dict(hw=[10]),
                        dict(udf_priority=90), dict(udf_policy="SCHED_RR")):
            with self.assertRaises(RuntimeError):
                runner.check_same_prio_assignment(self.cfg, self.assigned | changes)
        rr = self.cfg | {"scheduler": "rr", "rr": {"priority": 90}}
        assigned_rr = self.assigned | dict(tpcc_priority=90, udf_priority=90,
                                            tpcc_policy="SCHED_RR", udf_policy="SCHED_RR")
        runner.check_same_prio_assignment(rr, assigned_rr)
        with self.assertRaises(RuntimeError):
            runner.check_same_prio_assignment(rr, self.assigned)

    def test_physical_cgroups_allow_shared_hw_only_for_non_rr(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "CG", Path(tmp)):
            for group, weight in self.cfg["server"]["weights"].items():
                folder = runner.CG / group
                folder.mkdir()
                (folder / "cpu.weight").write_text(str(weight))
                (folder / "cgroup.procs").write_text("")
                (folder / "cpuset.cpus.effective").write_text("0,2")
            args = self.assigned, [set(self.assigned["hw"]), set(self.assigned["lw"])]
            rr = self.cfg | {"scheduler": "rr"}
            runner.check_groups(rr, *args)
            hw = runner.CG / "hw" / "cgroup.procs"
            lw = runner.CG / "lw" / "cgroup.procs"
            hw.write_text("10 11 21 22 23")
            for mode in ("ufs", "eevdf"):
                runner.check_groups(self.cfg | {"scheduler": mode}, *args)
            with self.assertRaises(RuntimeError):
                runner.check_groups(rr, *args)
            for path, invalid in ((hw, "10 11 21 22 23 999"), (lw, "21"),
                                  (hw.parent / "cpu.weight", "2"),
                                  (hw.parent / "cpuset.cpus.effective", "0")):
                original = path.read_text()
                path.write_text(invalid)
                with self.assertRaises(RuntimeError):
                    runner.check_groups(self.cfg, *args)
                path.write_text(original)

    def test_cpu_shares_use_actual_cpu_and_report_stalled_workers(self):
        labels = ("Average", "Median", "95th Percentile", "99th Percentile", "Maximum")
        summary = {"Final State": "EXIT", "Benchmark Type": "tpcc", "terminals": "2",
                   "Measured Requests": 300, "Elapsed Time (nanoseconds)": 30_000_000_000,
                   "Throughput (requests/second)": 10,
                   "Latency Distribution": {name + " Latency (microseconds)": 2250
                                            for name in labels}}
        initial = {"one": 5, "two": 9, "three": 10}
        udf = dict(udf_count=9, elapsed=30, final={"two": 13, "three": 15, "one": 5})
        row = runner.metrics(summary, udf, [21, 35], self.cfg, initial=initial)
        self.assertEqual(row["tpcc_cpu_pct"], 37.5)
        self.assertEqual(row["udf_cpu_pct"], 62.5)
        self.assertEqual(row["udf_min_runs"], 0)
        self.assertEqual(row["udf_runs_s"], .3)
        for changes, cpu in ((dict(udf_count=10), [21, 35]), ({}, [0, 35]),
                             (dict(final={"one": 5, "two": 18}), [21, 35]),
                             (dict(final={"one": 4, "two": 14, "three": 15}), [21, 35])):
            with self.assertRaises(RuntimeError):
                runner.metrics(summary, udf | changes, cpu, self.cfg, initial=initial)
