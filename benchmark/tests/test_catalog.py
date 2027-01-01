"""Offline catalog, CLI and suite integration tests."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import bench
from framework import catalog, results, runner, topology


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = self.root / "environment.toml"
        self.env.write_text('[server]\nhostname = "db.test"\n[client]\nhostname = "client.test"\n')
        self.enterContext(patch.dict("os.environ", UFS_ENVIRONMENT=str(self.env)))
        # Exercise flock on a test-only file, even while a live study holds the host lock.
        self.enterContext(patch.object(bench, "open", create=True,
                                       side_effect=lambda *_: (self.root / "runner.lock").open("a")))
        self.enterContext(patch.object(results, "ROOT", self.root / "results"))
        # Use a synthetic two-node layout on machines of any size.
        self.nodes = {0: list(range(0, 48, 2)), 1: list(range(1, 48, 2))}
        self.enterContext(patch.object(topology, "discover", return_value=self.nodes))

    def cli(self, *args):
        output = io.StringIO()
        with patch.object(sys, "argv", ["bench.py", *args]), redirect_stdout(output):
            bench.main()
        return output.getvalue()

    def test_shipped_profiles_and_default_config(self):
        definitions = catalog.load()
        default, = definitions.select()
        self.assertEqual(default.name, "tpcc_8")
        self.assertEqual(definitions.select(suite="quick"), [default])
        self.assertEqual([(b.cpus, b.clients, b.burns) for b in definitions.select(suite="full")],
                         [(8, 8, 8), (16, 16, 16), (24, 24, 24), (24, 24, 24), (8, 24, 24), (8, 8, 0),
                          (24, 24, 24)])
        self.assertEqual(default.config("ufs"), dict(cpus=list(range(0, 16, 2)), clients=8,
                         burns=8, warmup=10, seconds=60, limit=160, scheduler="ufs"))

    def test_schbench_needs_no_client_or_database(self):
        self.env.unlink()
        self.enterContext(patch("framework.schbench.cpus", return_value=[0, 1, 2, 3]))
        job, = catalog.load().select("schbench")
        cfg = job.config("eevdf")
        self.assertEqual((job.repeat, job.calibration, job.seconds, job.footprint_kb, job.operations),
                         (3, 10, 90, 256, 5))
        self.assertEqual(cfg["weight"], 100)
        self.assertNotIn("clients", cfg)
        self.assertIn("eevdf_schbench_4cpu", results.scenario(cfg))
        self.assertIn("10s calibration", self.cli("run", "schbench", "--dry-run"))
        with patch.object(runner, "check", return_value={}), \
                patch.object(bench.study, "revision", return_value=["a"*40, "baseline"]), \
                patch.object(results, "experiment") as run:
            self.cli("run", "schbench", "--revision", "baseline", "--repeat", "1")
            self.assertEqual(run.call_args.args[1], 1)
            self.assertEqual(run.call_args.kwargs["revision"], ["a"*40, "baseline"])
        for options in (["--burns", "1"], ["--warmup", "5"], ["--cpus", "2"],
                        ["--scheduler", "rr"], ["--instrument"],
                        ["--scheduler", "eevdf", "--revision", "main"]):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.cli("run", "schbench", *options, "--dry-run")
        with self.assertRaisesRegex(ValueError, "schbench"):
            self.cli("study", "schbench", "--calibrate", "--dry-run")

    def test_oversubscribed_suite_runs_24_clients_and_workers_on_eight_cores(self):
        definitions = catalog.load()
        job, = definitions.select(suite="oversubscribed")
        self.assertEqual(job.name, "tpcc_oversubscribed")
        self.assertIn(job, definitions.select(suite="full"))
        base, = definitions.select("tpcc_24")
        small, = definitions.select("tpcc_8")
        self.assertEqual(job.cpu_ids, [0, 2, 4, 6, 8, 10, 12, 14])
        self.assertEqual(job.repeat, base.repeat)
        for mode in bench.SCHEDULERS:
            with self.subTest(scheduler=mode):
                cfg = job.config(mode)
                self.assertEqual(cfg, base.config(mode) | {"cpus": small.cpu_ids})
                self.assertEqual(cfg, small.config(mode) | {"clients": 24, "burns": 24})
                for other in (base, small):
                    self.assertNotEqual(results.scenario(cfg), results.scenario(other.config(mode)))

    def test_numa_profile_changes_only_cpu_selection(self):
        definitions = catalog.load()
        numa, = definitions.select(suite="numa")
        self.assertEqual(numa.name, "tpcc_24_numa")
        self.assertIn(numa, definitions.select(suite="full"))
        base, = definitions.select("tpcc_24")
        self.assertEqual(numa.repeat, base.repeat)
        for mode in bench.SCHEDULERS:
            cfg = numa.config(mode)
            self.assertEqual(cfg, base.config(mode) | {"cpus": list(range(24))})
            self.assertNotEqual(results.scenario(cfg), results.scenario(base.config(mode)))
            self.assertEqual(results.scenario(cfg, "rr"), results.scenario(numa.config("rr")))
        for name in definitions.benchmarks:
            job, = definitions.select(name)
            if isinstance(job, catalog.Benchmark) and name != numa.name:
                self.assertEqual(job.cpu_ids, list(range(0, job.cpus * 2, 2)))
        self.assertIn("0-23", self.cli("run", numa.name, "--dry-run"))
        smaller, = definitions.select(numa.name, cpus=4)
        self.assertEqual(smaller.cpu_ids, [0, 1, 2, 3])
        for bad in (0, 1, "true"):
            with self.assertRaisesRegex(ValueError, "numa"):
                definitions.select(numa=bad)
        with self.assertRaisesRegex(ValueError, "numa"):
            definitions.select(numa.name, cpus=1)
        with self.assertRaisesRegex(ValueError, "cpu_stride"):
            definitions.select(cpu_stride=1)

    def test_large_profile_is_limited_by_the_host(self):
        definitions = catalog.load()
        job, = definitions.select(cpus=32)
        with self.assertRaises(topology.InsufficientCPUs):
            job.config("ufs")
        self.nodes.clear()
        self.nodes[0] = list(range(32))
        self.assertEqual(job.cpu_ids, list(range(32)))

    def test_small_host_skips_only_unsupported_profiles(self):
        self.nodes.clear()
        self.nodes[0] = list(range(16))
        with patch.object(runner, "check", return_value={}) as check, \
                patch.object(results, "experiment", return_value="trial") as run:
            output = self.cli("run", "--suite", "full", "--scheduler", "eevdf")
            self.assertIn("SKIPPED", output)
            self.assertIn("tpcc_24_numa", output)
            self.assertEqual([call.kwargs["benchmark"] for call in run.call_args_list],
                             ["tpcc_8", "tpcc_16", "tpcc_oversubscribed", "tpcc_standalone"])
            self.assertEqual(check.call_count, 4)
            self.assertIn("SKIPPED", self.cli("check", "tpcc_24"))
            self.assertEqual(check.call_count, 4)

    def test_local_client_placement_reaches_preview_run_and_baseline(self):
        self.env.write_text('[client]\nmode = "local"\n')
        profile = "tpcc_24_numa"
        remote, = catalog.load().select(profile)
        expected = remote.config("rr") | {"client_cpus": list(range(24, 48))}
        self.assertNotEqual(results.scenario(expected), results.scenario(remote.config("rr")))
        for preview in (self.cli("list"), self.cli("run", profile, "--dry-run")):
            self.assertIn("BenchBase CPU IDs", preview)
            self.assertIn("24-47", preview)
        with patch.object(runner, "check", return_value={}) as check, \
                patch.object(results, "experiment") as run:
            self.cli("run", profile, "--scheduler", "rr")
            check.assert_called_once_with(expected)
            self.assertEqual(run.call_args.args[0], expected)

    def test_local_client_skips_profiles_without_spare_cores(self):
        self.env.write_text('[client]\nmode = "local"\n')
        self.nodes.clear()
        self.nodes[0] = list(range(8))
        with patch.object(runner, "check") as check, patch.object(results, "experiment") as run:
            for args in (["check", "tpcc_8"], ["run", "tpcc_8"], ["study", "tpcc_8", "--calibrate"]):
                with self.subTest(args=args):
                    output = self.cli(*args)
                    self.assertIn("SKIPPED", output)
                    self.assertIn("spare physical core", output)
            check.assert_not_called()
            run.assert_not_called()
        self.assertFalse(results.ROOT.exists())

    def test_local_study_resume_requires_unchanged_placement(self):
        ssh = self.env.read_text()
        self.env.write_text('[client]\nmode = "local"\n')
        plan = json.loads(self.cli("study", "tpcc_24", "--calibrate", "--dry-run"))
        self.assertEqual(plan["placement"], dict(cpus=self.nodes[0], client_cpus=self.nodes[1]))
        folder = results.ROOT / "studies" / plan["id"]
        folder.mkdir(parents=True)
        results.save(folder / "plan.json", plan)
        args = ("study", "--resume", plan["id"], "--dry-run")
        self.assertEqual(json.loads(self.cli(*args)), plan)
        self.nodes[1].pop()
        with self.assertRaisesRegex(ValueError, "placement changed"):
            self.cli(*args)
        self.env.write_text(ssh)
        with self.assertRaisesRegex(ValueError, "Client mode"):
            self.cli(*args)

    def test_no_work_or_results_if_entire_study_is_unsupported(self):
        self.nodes.clear()
        self.nodes[0] = list(range(32))
        with patch.object(runner, "check") as check, patch.object(results, "experiment") as run:
            for args in (["list"], ["run", "--dry-run", "tpcc_24_numa"],
                         ["study", "tpcc_24_numa", "--calibrate", "--base", "HEAD"]):
                with self.subTest(args=args):
                    output = self.cli(*args)
                    self.assertIn("SKIPPED", output)
                    self.assertIn("two NUMA nodes", output)
            check.assert_not_called()
            run.assert_not_called()
        self.assertFalse(results.ROOT.exists())

    def test_same_priority_profile_and_overrides(self):
        definitions = catalog.load()
        shared, = definitions.select(suite="same_prio")
        self.assertEqual(shared.name, "tpcc_24_same_prio")
        self.assertEqual(definitions.select(suite="full")[-1], shared)
        default, = definitions.select("tpcc_24")
        for mode in bench.SCHEDULERS:
            cfg = shared.config(mode)
            self.assertEqual(cfg, default.config(mode) | {"same_prio": True})
            self.assertNotEqual(results.scenario(cfg), results.scenario(default.config(mode)))
            self.assertEqual(results.scenario(cfg, "rr"), results.scenario(shared.config("rr")))
        job, = definitions.select(shared.name, cpus=4, clients=3, burns=7)
        self.assertEqual((job.cpus, job.clients, job.burns), (4, 3, 7))
        for bad in (1, 0, "true", []):
            with self.assertRaisesRegex(ValueError, "boolean"):
                definitions.select(same_prio=bad)
        with self.assertRaisesRegex(ValueError, "Q17"):
            definitions.select(shared.name, burns=0)
        self.assertTrue(self.cli("run", "--dry-run", "--same-prio").strip().endswith("same"))
        self.assertTrue(self.cli("run", shared.name, "--dry-run", "--no-same-prio")
                        .strip().endswith("mixed"))

    def test_same_priority_run_passes_settings_to_runner(self):
        with patch.object(runner, "check", return_value={}) as check, \
                patch.object(results, "experiment") as run:
            self.cli("run", "tpcc_24_same_prio", "--scheduler", "rr")
            cfg = check.call_args.args[0]
            self.assertTrue(cfg["same_prio"])
            self.assertEqual(cfg["scheduler"], "rr")
            self.assertEqual(run.call_args.args[0], cfg)

    def test_inheritance_order_and_zero_burns(self):
        path = self.root / "custom.toml"
        path.write_text("""[defaults]
benchmark = "small"
warmup = 4
seconds = 15
repeat = 2
[benchmarks.large]
cpus = 12
clients = 18
seconds = 40
repeat = 4
[benchmarks.small]
cpus = 2
[suites]
both = ["small", "large"]
""")
        with patch.object(catalog, "PATH", path):
            definitions = catalog.load()
            self.assertEqual(definitions.select()[0].name, "small")
            jobs = definitions.select(suite="both", cpus=6, burns=0, warmup=7)
            self.assertEqual([(b.cpus, b.clients, b.burns, b.warmup, b.seconds, b.repeat)
                              for b in jobs], [(6, 6, 0, 7, 15, 2), (6, 18, 0, 7, 40, 4)])
            override, = definitions.select("large", repeat=1, seconds=5)
            self.assertEqual((override.repeat, override.seconds), (1, 5))
            self.assertEqual(definitions.select("large")[0].burns, 12)

    def test_validate_entire_catalog_before_starting_any_work(self):
        path = self.root / "custom.toml"
        original = catalog.PATH.read_text()
        with patch.object(catalog, "PATH", path), patch.object(runner, "check") as check:
            for bad in ('[benchmarks.x]\ncpus = 0', '[benchmarks.x]\ncpus = true',
                        '[benchmarks.x]\ncpus = 4\nburn = 0', '[benchmarks.x]\nclients = 2',
                        'invalid = []', 'invalid = ["missing"]',
                        'invalid = ["tpcc_8", "tpcc_8"]', 'invalid = "tpcc_8"'):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    path.write_text(original + "\n" + bad)
                    self.cli("run", "tpcc_8")
            check.assert_not_called()

    def test_local_inspection_and_bad_selections_never_contact_hosts(self):
        with patch.object(runner, "check") as check, patch.object(results, "experiment") as run:
            listing = self.cli("list")
            self.assertIn("tpcc_oversubscribed", listing)
            self.assertIn("Suite standard: tpcc_8, tpcc_16, tpcc_24", listing)
            preview = self.cli("run", "--dry-run", "--suite", "standard", "--scheduler", "RR")
            self.assertIn("Scheduler: RR", preview)
            self.assertIn("tpcc_24", preview)
            self.assertNotIn("tpcc_standalone", preview)
            for args in (["missing"], ["--suite", "missing"], ["--repeat", "0"]):
                with self.assertRaises(ValueError):
                    self.cli("run", *args)
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                self.cli("run", "tpcc_8", "--suite", "full")
            check.assert_not_called()
            run.assert_not_called()
        self.assertFalse(results.ROOT.exists())

    def test_suite_runs_sequentially_and_keeps_profiles_out_of_scenario_keys(self):
        visited = []

        def trial(folder, cfg, token, build_dir):
            folder.mkdir()
            visited.append((cfg["scheduler"], len(cfg["cpus"])))
            return dict(tpcc_req_s=4, p99_ms=2, udf_runs=1)

        with patch.object(runner, "check", return_value={}), patch.object(runner, "trial", trial):
            self.cli("run", "--suite", "standard", "--scheduler", "eevdf", "--repeat", "2")
        self.assertEqual(visited, [("eevdf", n) for n in (8, 8, 16, 16, 24, 24)])
        paths = list((results.ROOT / "experiments").glob("*/metadata.json"))
        self.assertEqual(len(paths), 3)
        for path in paths:
            record = json.loads(path.read_text())
            self.assertEqual((record["suite"], record["repeat"], record["status"]),
                             ("standard", 2, "valid"))
            profile, = catalog.load().select(record["benchmark"])
            self.assertEqual(record["scenario"], results.scenario(profile.config("eevdf")))
        self.assertEqual(results.baselines(), {})

    def test_check_and_stop_on_failed_experiment(self):
        with patch.object(runner, "check", return_value={}) as check, \
             patch.object(results, "experiment", side_effect=[None, RuntimeError("failed")]) as run:
            self.cli("check", "--suite", "standard")
            self.assertEqual(check.call_count, 3)
            run.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "failed"):
                self.cli("run", "--suite", "standard")
            self.assertEqual(run.call_count, 2)

    def test_preview_study_is_offline_and_seeded(self):
        with patch.object(runner, "check") as check, patch.object(results, "experiment") as run:
            plan = json.loads(self.cli("study", "tpcc_8", "--calibrate",
                                       "--pairs", "6", "--seed", "0", "--dry-run"))
            self.assertEqual(plan["pairs"][0]["A"][1], "HEAD")
            self.assertEqual((len(plan["pairs"]), plan["seed"]), (12, 0))
            self.assertEqual(plan["pairs"][0]["A"][0], plan["harness"])
            with self.assertRaisesRegex(ValueError, "distinct"):
                self.cli("study", "--base", "HEAD", "--candidate", "HEAD")
            check.assert_not_called()
            run.assert_not_called()
        self.assertFalse(results.ROOT.exists())

    def test_resume_repeats_only_interrupted_pair(self):
        from framework import study
        with patch.object(runner, "check", return_value={"kernel": "test"}), \
             patch.object(results, "experiment", side_effect=["one", "two", "three",
                                                             RuntimeError("stopped")]):
            with self.assertRaisesRegex(RuntimeError, "stopped"):
                self.cli("study", "--base", "HEAD", "--calibrate", "--pairs", "2")
        name, = [p.name for p in (results.ROOT / "studies").iterdir()]
        with self.assertRaisesRegex(ValueError, "stored plan"):
            self.cli("study", "--resume", name, "--seed", "1")
        with patch.object(runner, "check", return_value={"kernel": "other"}):
            with self.assertRaisesRegex(ValueError, "environment changed"):
                self.cli("study", "--resume", name)
        with patch.object(runner, "check", return_value={"kernel": "test"}), \
             patch.object(results, "experiment", side_effect=list("abcdef")) as run:
            self.cli("study", "--resume", name)
            self.assertEqual(run.call_count, 6)
            self.assertTrue(all(call.kwargs["instrument"] for call in run.call_args_list))
        plan = study.load(name)
        self.assertEqual(set(plan["pairs"][0]["ids"].values()), {"one", "two"})
        self.assertEqual(set(plan["pairs"][1]["ids"].values()), {"a", "b"})
        self.assertEqual(list(plan["abandoned"][0]["ids"].values()), ["three"])
        self.assertTrue(all(len(p["ids"]) == 2 for p in plan["pairs"]))
