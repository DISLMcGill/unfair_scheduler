import math
import unittest

from framework.analysis import effect
from framework.power import plan, _rank


class ThroughputPowerTests(unittest.TestCase):
    def test_exact_sign_thresholds(self):
        for size in [2, 4, 6, 8, 10, 12, 16, 20, 30, 42, 100, 200]:
            rank = _rank(size)
            for losses in {rank, max(0, rank - 1)}:
                bound = effect([0] * losses + [0.01] * (size - losses))["lower_pct"]
                self.assertEqual(bound is not None and bound > 0, losses < rank)

    def test_empirical_sign_power(self):
        # Both orders have a 75% win probability for a 1% improvement.
        gaps = [0, -0.01, 0, 0.01]
        plans = plan(iter(gaps))
        self.assertEqual(set(plans), {0.5, 1, 2})
        self.assertIsNone(plan(gaps, max_pairs=28)[1]["pairs"])
        self.assertEqual(plans[1]["pairs"], 30)
        self.assertAlmostEqual(plans[1]["power"],
                               sum(math.comb(30, i) * .75**i * .25**(30-i)
                                   for i in range(21, 31)))
        self.assertEqual(plans[2]["pairs"], 6)
        self.assertEqual(plans[2]["power"], 1)

    def test_order_effect_and_ties(self):
        # The second trial improves by precisely the target half of the time.
        # B wins every AB comparison. A tie in BA fails the strict sign check.
        row = plan([math.log1p(.01), 0])[1]
        self.assertEqual((row["p_ab"], row["p_ba"]), (1, .5))
        self.assertEqual(row["pairs"], 30)
        self.assertAlmostEqual(row["power"], sum(math.comb(15, i) for i in range(6, 16))/2**15)
        self.assertIsNone(plan([-.03] * 4)[2]["pairs"])

    def test_uncertainty(self):
        self.assertIsNone(plan([0] * 4)[1]["conservative_pairs"])
        self.assertEqual(plan([0] * 100)[1]["conservative_pairs"], 16)

    def test_strict_small_gap_bound(self):
        x = math.log1p(.01)
        p = plan([x, -x, x, -x] + [0]*4)
        self.assertEqual(p[1]["small_gaps"], 4)
        self.assertIsNone(p[1]["conservative_pairs"])
        self.assertEqual(p[1]["sufficient_pairs"], 716)
        self.assertEqual(p[2]["sufficient_pairs"], 40)
        self.assertAlmostEqual(p[2]["small_gap_lower"]**8, .05/3)
        q = p[1]["small_gap_lower"]
        self.assertAlmostEqual(sum(math.comb(8, i)*q**i*(1-q)**(8-i)
                                   for i in range(4, 9)), .05/3)
        self.assertIsNone(plan([0]*8, max_pairs=38)[1]["sufficient_pairs"])
        self.assertIsNone(plan([x, -x]*4)[1]["sufficient_pairs"])

    def test_input_validation(self):
        for gaps in ([], [0, math.nan], [math.inf]):
            with self.assertRaises(ValueError):
                plan(gaps)
        with self.assertRaises(ValueError):
            plan([0, 0], max_pairs=5)


class CalibrationTests(unittest.TestCase):
    def samples(self):
        return [dict(scheduler="ufs", commit="same", arm=arm, pair=i,
                     tpcc_req_s=rate, p95_ms=2, p99_ms=3)
                for i, order in enumerate(("AB", "BA"))
                for arm, rate in zip(order, (100, 103))]

    def test_second_run_advantage_survives_label_balance(self):
        from framework.analysis import repeatability
        report = repeatability(self.samples())
        metric = report["metrics"]["tpcc_req_s"]
        self.assertAlmostEqual(metric["second_vs_first"]["median_pct"], 3)
        self.assertAlmostEqual(metric["absolute_log_gap_pct"], 100 * math.log(1.03))
        self.assertAlmostEqual(metric["cv_pct"], math.sqrt(3) / 101.5 * 100)
        self.assertIsNone(report["sign_test_pairs"][2]["pairs"])
        self.assertEqual(report["metrics"]["p99_ms"]["cv_pct"], 0)

    def test_no_pooling(self):
        from framework.analysis import repeatability
        for changes in ({"commit": "other"}, {"scheduler": "rr"}, {"pair": 2}, {"arm": "B"}):
            rows = self.samples()
            rows[0].update(changes)
            with self.assertRaises(ValueError):
                repeatability(rows)
        with self.assertRaises(ValueError):
            repeatability(self.samples()[:-1])
