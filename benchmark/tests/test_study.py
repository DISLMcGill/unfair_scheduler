import tempfile
from pathlib import Path
import unittest

from benchmark import probes, study


class StudyTests(unittest.TestCase):
    def test_self_pairs(self):
        plan = study.design("same", [], 10, 170)
        self.assertEqual(len(plan), 20)
        for block in range(10):
            self.assertEqual({p["scheduler"] for p in plan[2*block:2*block+2]}, {"ufs", "rr"})
        for mode in ("rr", "ufs"):
            pairs = [p for p in plan if p["scheduler"] == mode]
            self.assertTrue(all(p["A"] == p["B"] for p in pairs))
            self.assertEqual(sum(p["order"] == "BA" for p in pairs), 5)

    def test_multiple_candidates(self):
        plan = study.design("base", ["one", "two"], 6, 42)
        self.assertEqual(plan, study.design("base", ["one", "two"], 6, 42))
        for b in ("one", "two"):
            self.assertEqual(sum(p["B"] == b and p["order"] == "AB" for p in plan), 3)
        with self.assertRaises(ValueError):
            study.design("base", [], 3, 42)

    def test_raw_timing(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td)/"test.csv"
            f.write_text("Name,header\n2,Payment,100.500,55000,1,1\n1,NewOrder,100.6,1000,1,1\n")
            bins = probes.transaction_bins(f, 100)
            self.assertEqual(bins[0]["n"], 2)
            self.assertEqual(bins[0]["stalls"], [[0.5, 55000, 1]])


class InferenceTests(unittest.TestCase):
    @staticmethod
    def trial(tps=100, p95=5, vacuum=False, runs=5):
        return dict(tpcc_req_s=tps, p95_ms=p95, p99_ms=10, burns=8,
                    udf_runs=runs, vacuum=vacuum, throttled=False)

    def test_exact_median_interval(self):
        import math
        from benchmark.analysis import effect
        self.assertIsNone(effect([0]*5)["lower_pct"])
        six = effect([math.log(x) for x in [1.01, 1.03, .97, .98, 1, 1]])
        self.assertAlmostEqual(six["coverage"], .96875)
        self.assertAlmostEqual(six["lower_pct"], -3)
        self.assertAlmostEqual(six["upper_pct"], 3)
        self.assertAlmostEqual(six["median_pct"], 0)
        ten = effect([math.log(1+x/100) for x in range(10)])
        self.assertAlmostEqual(ten["lower_pct"], 1)
        self.assertAlmostEqual(ten["upper_pct"], 8)

    def test_joint_rule(self):
        from benchmark.analysis import assess
        for b, outcome in [
            (self.trial(105, 4), "improvement"), (self.trial(105, 6), "regression"),
            (self.trial(95, 4), "regression"), (self.trial(100, 5), "inconclusive"),
            (self.trial(vacuum=True), "environmentally confounded"),
            (self.trial(runs=0), "no background progress"),
        ]:
            self.assertEqual(assess([(self.trial(), b)]*6)["outcome"], outcome)
        self.assertEqual(assess([(self.trial(), self.trial(110))]*2)["outcome"], "inconclusive")

    def test_same_priority_does_not_call_a_one_sided_gain_an_improvement(self):
        from benchmark.analysis import assess
        a = dict(self.trial(), udf_runs_s=5, udf_min_runs=1)
        b = dict(self.trial(110, 4), udf_runs_s=3, udf_min_runs=1)
        report = assess([(a, b)] * 6)
        self.assertEqual(report["outcome"], "review both workloads")
        self.assertAlmostEqual(report["effects"]["udf_runs_s"]["median_pct"], -40)
        stalled = dict(b, udf_min_runs=0)
        self.assertEqual(assess([(a, stalled)] * 6)["outcome"], "no background progress")
        zero = dict(stalled, udf_runs=0, udf_runs_s=0)
        self.assertNotIn("udf_runs_s", assess([(a, zero)] * 6)["effects"])

    def test_reject_duplicate_and_unfinished(self):
        from unittest.mock import patch
        from benchmark.analysis import analyze
        with patch.object(study, "load") as load:
            for ids in ({"A":"one"}, {"A":"one","B":"one"}):
                load.return_value = {"pairs":[{"ids":ids}]}
                with self.assertRaises(ValueError):
                    analyze("example")

    def test_offline_analysis_rejects_mismatched_ref(self):
        from unittest.mock import patch
        from benchmark import analysis, results
        record = {"id": "test", "study": "plan", "config": {}, "commit": "unexpected"}
        with patch.object(results, "record", return_value=record):
            with self.assertRaisesRegex(ValueError, "does not match"):
                analysis.verified({"id":"plan", "configs":{"ufs":{}}},
                                  {"scheduler":"ufs", "A":["ref"], "ids":{"A":"test"}}, "A")
