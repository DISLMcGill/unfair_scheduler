"""Offline checks. No Docker, SSH, PostgreSQL, or sudo required."""
import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import bench
from framework import BENCHMARK_DIR, catalog, config, server, results, runner, client, topology

HISTOGRAMS = (
    "Aborted Transactions:\nNewOrder/01 [10]\n\n"
    "Rejected Transactions (Server Retry):\nPayment/02 [1]\n\n"
    "\x1b[0;1mUnexpected SQL Errors:\x1b[0;0m\n<EMPTY>\n\n"
    "Unknown Status Transactions:\n<EMPTY>\n\n"
)


def workload(scheduler="ufs", **changes):
    with patch.object(topology, "discover", return_value={0: list(range(0, 48, 2))}):
        return catalog.load().select(**changes)[0].config(scheduler)


class LayoutTests(unittest.TestCase):
    def test_benchmark_files_and_scheduler_sources_have_separate_roots(self):
        directory = Path(bench.__file__).resolve().parent
        self.assertEqual(catalog.PATH, directory / "benchmarks.toml")
        self.assertEqual(config.DEFAULT, directory / "environment.toml")
        self.assertEqual(results.ROOT, directory / "results")
        self.assertEqual(runner.REPO, directory.parent)
        for source in runner.SOURCES:
            self.assertTrue((runner.REPO / source).is_file(), source)

    def test_preview_from_either_directory(self):
        def preview(cwd, script):
            return subprocess.check_output(
                [sys.executable, script, "run", "--suite", "full", "--dry-run"],
                cwd=cwd, text=True)

        plan = preview(BENCHMARK_DIR, "bench.py")
        self.assertIn("tpcc_8", plan)
        self.assertEqual(plan, preview(runner.REPO, "benchmark/bench.py"))


class WorkloadTests(unittest.TestCase):
    def test_kernel_directory_matches_makefile(self):
        for release in ("6.17.6", "6.17.6-generic", "6.17.6+custom-amd64"):
            with patch.object(runner.platform, "release", return_value=release):
                self.assertEqual(runner.kernel_dir(), "linux-6.17.6")

    @patch.object(topology, "discover", new=lambda: {0: list(range(8))})
    @patch.object(config, "local_client", new=lambda: False)
    def test_cli_runs_one_scheduler_and_defaults_to_ufs(self):
        for extra, expected in (([], "ufs"), (["--scheduler", "RR"], "rr"),
                                (["--scheduler", "eevdf"], "eevdf")):
            with patch.object(sys, "argv", ["bench.py", "run", *extra]):
                args = bench.arguments()
                self.assertEqual(args.scheduler, expected)
                with redirect_stdout(io.StringIO()):
                    job, = bench.select(args)
                self.assertEqual(job.repeat, 3)

    def test_native_trials_refuse_sched_ext_and_never_start_loader(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "SCX", Path(tmp)), \
             patch.object(runner, "check_idle"), patch.object(runner.sp, "Popen") as launch, \
             patch.object(runner, "rr_settings", return_value={"priority": 90}), \
             redirect_stdout(io.StringIO()):
            state = Path(tmp) / "state"
            seq = Path(tmp) / "enable_seq"
            state.write_text("disabled")
            for name in ("eevdf", "rr"):
                seq.write_text("12")
                cfg = workload(scheduler=name) | {"rr": {"priority": 90}}
                with self.assertRaises(RuntimeError):
                    with runner.scheduler(Path(tmp), cfg) as loader:
                        self.assertEqual(loader, (None, "12"))
                        seq.write_text("13")
                state.write_text("enabled")
                with self.assertRaises(RuntimeError):
                    runner.verify_scheduler(None, "13")
                state.write_text("disabled")
            launch.assert_not_called()

    def test_rr_pins_only_tagged_backends_and_checks_priority(self):
        cpus = {0, 2}
        with patch.object(server, "assign") as assign, \
             patch.object(os, "sched_setaffinity") as affinity, \
             patch.object(os, "sched_setscheduler") as policy:
            server.assign_clients({42}, cpus, 90)
            assign.assert_not_called()
            affinity.assert_called_once_with(42, cpus)
            policy.assert_called_once_with(42, os.SCHED_RR, os.sched_param(90))
            server.assign_clients({43}, cpus, 0)
            assign.assert_called_once_with("hw", {43}, cpus)
            self.assertEqual(policy.call_count, 1)
        with patch.object(os, "sched_getscheduler", return_value=os.SCHED_RR), \
             patch.object(os, "sched_getaffinity", return_value=cpus), \
             patch.object(os, "sched_getparam", return_value=os.sched_param(90)):
            self.assertEqual(server.live_backends({42}, cpus, 90), {42})
            for wrong_cpus, priority in ((cpus, 0), (cpus, 89), ({0}, 90)):
                with self.assertRaises(RuntimeError):
                    server.live_backends({42}, wrong_cpus, priority)

    def test_rr_cpu_totals_keep_exited_clients_last_sample(self):
        usage = runner.CpuUsage(rr=True)
        with patch.object(runner, "usage", return_value=10) as cgroup, \
             patch.object(runner, "read", side_effect=["10000 0 1", "20000 0 1",
                                                      FileNotFoundError(), "35000 0 1"]):
            self.assertEqual(usage.sample([20, 21]), ({20, 21}, [30, 10]))
            self.assertEqual(usage.sample([20, 21]), ({21}, [45, 10]))
            cgroup.assert_called_with("lw")

    def test_equal_counts_and_oversubscription(self):
        default = workload()
        self.assertEqual(default["cpus"], list(range(0, 16, 2)))
        self.assertEqual((default["clients"], default["burns"]), (8, 8))
        self.assertEqual(workload(burns=0)["burns"], 0)
        self.assertEqual(workload(clients=24, burns=24)["cpus"], default["cpus"])
        for bad in (dict(clients=0), dict(burns=-1), dict(seconds=0), dict(cpus=0)):
            with self.assertRaises(ValueError):
                workload(**bad)

    def test_xml_is_private_and_stable_across_trials(self):
        xml = """<parameters><url>jdbc:postgresql://db.example.org:5432/benchbase?sslmode=disable&amp;ApplicationName=tpcc&amp;other=1</url>
          <username>admin</username><password>private</password><terminals>24</terminals>
          <works><work><time>30</time><warmup>10</warmup></work></works></parameters>"""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "config.xml"
            src.write_text(xml)
            with patch.object(client, "CONFIG", src), patch.object(client, "JAR", src):
                site = config.load(BENCHMARK_DIR / "environment.example.toml")
                cfg = dict(workload(), endpoint=site.endpoint())
                a, info = client.configure(cfg, "trial_a")
                b, other = client.configure(cfg, "trial_b")
            self.assertEqual(info, other)
            self.assertNotIn("private", json.dumps(info))
            self.assertIn("ApplicationName=trial_a_tpcc&other=1", a.findtext("url"))
            self.assertIn("trial_b_tpcc", b.findtext("url"))
            self.assertEqual(a.findtext("terminals"), "8")
            self.assertEqual(a.findtext("works/work/time"), "60")
            self.assertEqual(src.read_text(), xml)

    def test_restart_invalidates_run(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "SCX", Path(tmp)):
            (Path(tmp) / "root").mkdir()
            for name, value in (("state", "enabled"), ("root/ops", "ufs"), ("enable_seq", "1")):
                (Path(tmp) / name).write_text(value)
            proc = argparse.Namespace(poll=lambda: None)
            runner.verify_scheduler(proc, "1")
            with self.assertRaises(RuntimeError):
                runner.verify_scheduler(proc, "2")

    def test_extract_benchbase_metrics_and_reject_wrong_trial(self):
        labels = ["Average", "Median", "95th Percentile", "99th Percentile", "Maximum"]
        summary = {"Final State": "EXIT", "Benchmark Type": "tpcc", "terminals": "8",
                   "Measured Requests": 600, "Elapsed Time (nanoseconds)": 60_000_000_000,
                   "Throughput (requests/second)": 10,
                   "Latency Distribution": {name + " Latency (microseconds)": 2250
                                            for name in labels}}
        udf = dict(udf_count=180, elapsed=60)
        row = runner.metrics(summary, udf, [290, 190], workload())
        self.assertEqual(row["p99_ms"], 2.25)
        self.assertEqual(row["udf_runs_s"], 3)
        for cfg in (workload(clients=24), workload(seconds=30)):
            with self.assertRaises(RuntimeError):
                runner.metrics(summary, udf, [290, 190], cfg)
        with self.assertRaises(RuntimeError):
            runner.metrics(summary | {"Final State": "ERROR"}, udf, [290, 190], workload())

    def test_compressed_cpu_masks_for_both_sockets(self):
        self.assertEqual(server.cpu_mask([0]), "0")
        self.assertEqual(server.cpu_mask({0, 2, 4}), "0,2,4")
        self.assertEqual(server.cpu_mask(range(24)), "0-23")
        self.assertEqual(server.cpu_mask([5, 0, 1, 3, 4]), "0-1,3-5")
        cfg = workload(cpus=24) | {"cpus": list(range(24)), "server": {"weights": server.GROUPS}}
        assigned = {"hw": [1], "lw": [2]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "CG", Path(tmp)):
            for group, weight in server.GROUPS.items():
                folder = runner.CG / group
                folder.mkdir()
                (folder / "cpu.weight").write_text(str(weight))
                (folder / "cpuset.cpus.effective").write_text("0-23\n")
            runner.check_groups(cfg, assigned, [{1}, {2}])
            (runner.CG / "lw" / "cpuset.cpus.effective").write_text("0-22\n")
            with self.assertRaisesRegex(RuntimeError, "CPU set changed"):
                runner.check_groups(cfg, assigned, [{1}, {2}])

    def test_server_restores_cpus_on_aborted_startup(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(server, "ROOT", Path(tmp)):
            for group in server.GROUPS:
                path = Path(tmp) / group
                path.mkdir()
                (path / "cpuset.cpus").write_text("0,2,4,6\n")
                (path / "cpuset.cpus.effective").write_text("0,2")
            with patch.object(server, "psql", return_value="") as sql, \
                 patch.object(server, "emit"), patch.object(server, "control", side_effect=TimeoutError):
                with self.assertRaises(TimeoutError):
                    server.watch(workload(cpus=2), "ufs_1234567890abcdef")
            for group in server.GROUPS:
                self.assertEqual((Path(tmp) / group / "cpuset.cpus").read_text(), "0,2,4,6\n")
            self.assertIn("ufs_1234567890abcdef_tpcc", str(sql.call_args_list))
            self.assertNotIn("TRUNCATE", str(sql.call_args_list))

    def test_scoped_cleanup_signals_workers_before_waiting(self):
        token = "ufs_1234567890abcdef"
        worker = Mock()
        calls = []

        def sql(query, **options):
            calls.append(query)
            return worker if options.get("worker") else ""

        worker.wait.side_effect = lambda **kwargs: calls.append("wait")
        # Fail after launching Q17 but before assigning PIDs. No real cgroup writes.
        with patch.object(server, "GROUPS", {}), patch.object(server, "psql", sql), \
             patch.object(server, "emit"), patch.object(server, "control", return_value=None), \
             patch.object(server, "sessions", side_effect=[{123}, {456}, set(), set()]), \
             patch.object(server.time, "sleep") as pause, \
             patch.object(server, "wait_group", side_effect=[{123}, TimeoutError]):
            with self.assertRaises(TimeoutError):
                server.watch(workload(burns=2), token)
        pause.assert_called_once_with(.05)
        terminate, = [query for query in calls if "pg_terminate_backend" in query]
        self.assertIn("pg_terminate_backend(pid)", terminate)
        self.assertIn(f"'{token}_udf'", terminate)
        self.assertLess(calls.index(terminate), calls.index("wait"))
        self.assertEqual(worker.wait.call_count, 2)
        self.assertEqual(calls[-1], "DELETE FROM public.udf_runs WHERE worker_id IN "
                         f"('{token}_1','{token}_2')")


class BaselineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(results, "ROOT", Path(tmp.name)))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))

    def create(self, name, cfg, values=(100, 103, 101), status="valid"):
        folder = results.ROOT / "experiments" / name
        folder.mkdir(parents=True)
        for i in range(1, len(values) + 1):
            trial = folder / f"run_{i:03}"
            trial.mkdir()
            (trial / "client.log").write_text(HISTOGRAMS)
        rows = [dict(tpcc_req_s=n, udf_runs=0) for n in values]
        results.save(folder / "metadata.json", dict(
            id=name, config=cfg, scenario=results.scenario(cfg), status=status, trials=rows,
            repeat=3, summary=results.aggregate(rows)))

    def test_same_priority_requires_progress_and_separate_reference(self):
        self.create("mixed", workload())
        self.create("same", workload(same_prio=True))
        with self.assertRaisesRegex(ValueError, "differs"):
            results.compare("mixed", "same")
        with self.assertRaisesRegex(ValueError, "every Q17 worker"):
            results.promote("same", "missing worker counts")
        self.assertEqual(results.baselines(), {})

    def test_error_histograms_override_successful_exit(self):
        self.create("archived", workload())
        path = results.ROOT / "experiments/archived/run_002/client.log"
        path.write_text("stack trace\n" * 10000 + HISTOGRAMS)
        results.record("archived")
        for bad in (HISTOGRAMS.replace("<EMPTY>", "Payment/02 [60886]", 1),
                    HISTOGRAMS.replace("Transactions:\n<EMPTY>", "Transactions:\nStockLevel/05 [1]"),
                    HISTOGRAMS.rstrip(), HISTOGRAMS * 2, ""):
            path.write_text(bad)
            with self.assertRaisesRegex(ValueError, "histogram"):
                results.promote("archived", "should fail")
        self.assertEqual(results.baselines(), {})

    def test_promote_compare_and_revert(self):
        cfg = workload()
        self.create("original", cfg)
        self.create("candidate", cfg, (202, 180, 203))
        results.promote("original", "first")
        results.compare("candidate")
        self.assertIn("+100.00%", self.out.getvalue())
        self.assertIn("n/a", self.out.getvalue())
        results.promote("candidate", "improved")
        results.promote("original", "revert")
        history = results.baselines()[results.scenario(cfg)]
        self.assertEqual([x["id"] for x in history], ["original", "candidate", "original"])

    def test_compare_saved_schedulers(self):
        cfg = workload()
        self.create("original", cfg)
        self.create("candidate", cfg)
        self.create("eevdf", workload(scheduler="eevdf"))
        self.create("rr", workload(scheduler="rr") | {"rr": {"priority": 90}}, (150, 152, 151))
        for key in ("original", "rr", "eevdf"):
            results.promote(key, "initial")
        self.assertEqual(len(results.baselines()), 3)
        results.compare("candidate")
        results.compare("candidate", against="rr")
        results.compare("eevdf", "candidate")
        self.assertIn("Reference UFS original  Candidate UFS candidate", self.out.getvalue())
        self.assertIn("Reference RR rr  Candidate UFS candidate", self.out.getvalue())
        self.assertIn("Reference EEVDF eevdf  Candidate UFS candidate", self.out.getvalue())
        self.create("other", workload(clients=24))
        with self.assertRaises(ValueError):
            results.compare("other", against="rr")
        with self.assertRaises(ValueError):
            results.compare("rr", "other")
        with self.assertRaises(ValueError):
            results.compare("rr", "candidate", "eevdf")

    def test_rr_comparisons_reject_different_kernel_settings(self):
        cfg = workload(scheduler="rr")
        for timeslice in (100, 200):
            settings = dict(priority=90, sched_rr_timeslice_ms=timeslice)
            self.create(f"rr_{timeslice}", cfg | {"rr": settings})
        results.promote("rr_100", "initial")
        with self.assertRaisesRegex(ValueError, "environment differs"):
            results.compare("rr_200")

    def test_native_experiments_do_not_build_ufs(self):
        with patch.object(runner, "build") as build, \
             patch.object(runner, "trial", side_effect=RuntimeError("test stop")):
            for kind in ("rr", "eevdf"):
                with self.assertRaisesRegex(RuntimeError, "test stop"):
                    results.experiment(workload(scheduler=kind), 1, kind)
        build.assert_not_called()

    def test_revision_tracking_and_temporary_build(self):
        repo = results.ROOT / "checkout"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

        git("init", "-q", "-b", "experiment/test")
        for name in runner.SOURCES:
            (repo / name).write_text("original\n")
        (repo / "Makefile").write_text("build:\n\t@true\nloader:\n\tcp scx_ufs.c scx_ufs\n")
        git("add", "--", *runner.SOURCES)
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "test")
        commit = git("rev-parse", "HEAD")

        def trial(folder, cfg, token, build_dir):
            folder.mkdir()
            (folder / "client.log").write_text(HISTOGRAMS)
            self.assertEqual((build_dir / "scx_ufs").read_text(),
                             (repo / "scx_ufs.c").read_text())
            return dict(tpcc_req_s=1, p99_ms=2, udf_runs=3)

        with patch.object(runner, "REPO", repo), patch.object(runner, "trial", side_effect=trial):
            for dirty in (False, True):
                if dirty:
                    (repo / "scx_ufs.c").write_text("modified\n")
                identifier = results.experiment(workload(), 1, "test")
                record = results.record(identifier)
                self.assertEqual(record["branch"], "experiment/test")
                self.assertEqual(record["commit"], commit)
                self.assertEqual(record["scheduler_dirty"], dirty)
                folder = results.ROOT / "experiments" / identifier
                self.assertEqual([p.name for p in folder.iterdir() if p.is_dir()], ["run_001"])
                self.assertEqual((folder / "scheduler.patch").exists(), dirty)
                if dirty:
                    self.assertIn("+modified", (folder / "scheduler.patch").read_text())
        self.assertEqual(git("rev-parse", "HEAD"), commit)

    def test_reject_incomplete_failed_or_incompatible(self):
        self.create("base", workload())
        self.create("short", workload(), (1,))
        self.create("failed", workload(), status="invalid")
        self.create("other", workload(seconds=30))
        for bad in ("short", "failed", "../base"):
            with self.assertRaises(ValueError):
                results.promote(bad, "no")
        with self.assertRaises(ValueError):
            results.compare("base", "other")

    def test_build_of_a_commit_before_the_rename(self):
        repo = results.ROOT / "checkout"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

        git("init", "-q")
        for name in runner.OLD_SOURCES:
            (repo / name).write_text("old\n")
        (repo / "Makefile").write_text(
            "build:\n\t@true\nloader:\n\tcp scx_weightedcg.c scx_weightedcg\n")
        git("add", "--", *runner.OLD_SOURCES)
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "old")
        commit = git("rev-parse", "HEAD")
        for old, new in zip(runner.OLD_SOURCES[:3], runner.SOURCES):
            git("mv", old, new)
        build_dir = results.ROOT / "build"
        build_dir.mkdir()
        with patch.object(runner, "REPO", repo):
            runner.build(results.ROOT, build_dir, commit, snapshot=True)
        self.assertEqual((build_dir / "scx_ufs").read_text(), "old\n")

    def test_invalid_trial_is_archived_without_promotion(self):
        with patch.object(runner, "build", return_value="abc"), \
             patch.object(runner, "trial", side_effect=RuntimeError("startup failed")):
            with self.assertRaisesRegex(RuntimeError, "startup failed"):
                results.experiment(workload(), 3, "trial")
        path, = (results.ROOT / "experiments").glob("*/metadata.json")
        self.assertEqual(json.loads(path.read_text())["status"], "invalid")
        self.assertEqual(results.baselines(), {})
        self.assertIn("invalid", (results.ROOT / "history.csv").read_text())
