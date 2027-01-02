"""Offline checks for the native Figure 7 workload."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from framework import results, schbench, topology


class SchbenchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = dict(cpus=list(range(96)), calibration=10, seconds=90,
                        footprint_kb=256, operations=5)

    def report(self, phase="measurement", *, ops="weightedcg", workers=96, **overrides):
        calibration = phase == "calibration"
        data = {"runtime": 10 if calibration else 90, "rps_pct50.0": 8024,
                "wakeup_latency_pct50.0": 9, "wakeup_latency_pct99.0": 211,
                "request_latency_pct50.0": 11344, "request_latency_pct99.0": 12080,
                "wakeup_latency_pct99.9": 900 if calibration else 507,
                "request_latency_pct99.9": 18880 if calibration else 12464}
        flags = "--calibrate -r 10" if calibration else "-r 90"
        cmd = f"./schbench -F 256 -n 5 {flags} -j -"
        report = {"normal": {"sched_ext": ops, "cmdline": cmd}, "int": data | overrides}
        (self.root / f"{phase}.json").write_text(json.dumps(report))
        (self.root / f"{phase}.log").write_text(
            f"setting worker threads to {workers}\ncurrent rps: 8150.07\n"
            f"average rps: {8500.55 if calibration else 8118.18}\n")

    def test_only_final_measurement_counts_but_both_phases_are_validated(self):
        self.report("calibration")
        self.report()
        self.assertEqual(schbench.read_trial(self.root, self.cfg, {"weightedcg"}),
                         dict(schbench_req_s=8118.18, wake_p50_us=9, wake_p99_us=211, wake_p999_us=507,
                              request_p50_us=11344, request_p99_us=12080, request_p999_us=12464))
        with self.assertRaisesRegex(ValueError, "command"):
            schbench.read_trial(self.root, self.cfg | {"operations": 4}, {"weightedcg"})
        self.report("calibration", workers=48)
        with self.assertRaises(ValueError):
            schbench.read_trial(self.root, self.cfg, {"weightedcg"})

    def test_rejects_mismatched_metadata_or_invalid_counters(self):
        for changes in (dict(ops="disabled"), dict(runtime=10), dict(workers=95),
                        {"wakeup_latency_pct99.9": -1}, {"request_latency_pct99.9": None},
                        {"wakeup_latency_pct50.0": None}, {"request_latency_pct99.0": -1}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.report(**changes)
                schbench.parse(self.root, "measurement", self.cfg, {"weightedcg"})
        for rates in ("", "average rps: 0.00\n", "average rps: 1\naverage rps: 2\n"):
            self.report(ops="disabled")
            (self.root / "measurement.log").write_text("setting worker threads to 96\n" + rates)
            with self.subTest(rates=rates), self.assertRaises(ValueError):
                schbench.parse(self.root, "measurement", self.cfg, {"disabled"})

    def test_compare_rechecks_raw_reports_and_workload_identity(self):
        self.enterContext(patch.object(results, "ROOT", self.root))
        for mode, ops in (("ufs", "ufs"), ("eevdf", "disabled")):
            folder = results.ROOT / "experiments" / mode
            self.root = folder / "run_001"
            self.root.mkdir(parents=True)
            self.report("calibration", ops=ops)
            self.report(ops=ops)
            cfg = dict(self.cfg, workload="schbench", scheduler=mode,
                       schbench_sha256="same", weight=100)
            row = schbench.read_trial(self.root, cfg, {ops})
            if mode == "eevdf":  # recorded before p50 and p99 were kept
                row = {k: v for k, v in row.items() if "_p50_" not in k and "_p99_" not in k}
            data = dict(id=mode, config=cfg, repeat=1, status="valid", trials=[row])
            results.save(folder / "metadata.json", data)
        with patch("builtins.print") as output:
            results.compare("eevdf", "ufs")
            self.assertIn("request_p999_us", str(output.call_args_list))
            self.assertIn("wake_p50_us", str(output.call_args_list))
        cfg["schbench_sha256"] = "different"
        results.save(folder / "metadata.json", data)
        with self.assertRaisesRegex(ValueError, "environment differs"):
            results.compare("eevdf", "ufs")
        self.report(ops="disabled", **{"request_latency_pct99.9": 20000})
        with self.assertRaisesRegex(ValueError, "raw results disagree"):
            results.record("eevdf")

    def test_requires_contiguous_and_unrestricted_online_cpus(self):
        online = self.enterContext(patch.object(topology, "cpu_list", return_value={0, 1, 2, 3}))
        allowed = self.enterContext(patch.object(schbench.os, "sched_getaffinity"))
        allowed.return_value = online.return_value
        self.assertEqual(schbench.cpus(), [0, 1, 2, 3])
        allowed.return_value = {0, 1, 3}
        with self.assertRaises(topology.InsufficientCPUs):
            schbench.cpus()
        online.return_value = allowed.return_value
        with self.assertRaises(topology.InsufficientCPUs):
            schbench.cpus()

    def test_cgroup_cleanup_on_weight_mismatch_and_workload_failure(self):
        self.enterContext(patch.object(schbench, "CGROUP", self.root))
        self.enterContext(patch.object(schbench.secrets, "token_hex", return_value="trial"))
        group = self.root / "ufs-schbench-trial"
        group.mkdir()
        run = self.enterContext(patch.object(schbench.sp, "run"))
        for weight, error in (("1", RuntimeError), ("100", TimeoutError)):
            (group / "cpu.weight").write_text(weight)
            with self.subTest(weight=weight), self.assertRaises(error):
                with schbench.background() as created:
                    self.assertEqual(created, group)
                    raise TimeoutError
            self.assertEqual([(c.args[0][2], c.args[0][-1]) for c in run.call_args_list],
                             [("mkdir", group), ("rmdir", group)])
            run.reset_mock()

    def test_changed_binary_aborts_before_launch(self):
        binary = self.root / "schbench"
        binary.write_bytes(b"replacement")
        self.cfg["schbench_sha256"] = hashlib.sha256(b"original").hexdigest()
        with patch.object(schbench, "BINARY", binary), \
                patch.object(schbench, "cpus", return_value=self.cfg["cpus"]), \
                patch.object(schbench, "background"), patch.object(schbench.sp, "run") as launch:
            with self.assertRaises(RuntimeError):
                schbench.run(self.root, self.cfg, {"weightedcg"}, Mock())
            launch.assert_not_called()
