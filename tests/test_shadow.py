"""Tests for the shadow forecast. Run: python -m unittest discover tests"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import shadow


class TestDistribution(unittest.TestCase):
    def test_probabilities_sum_to_one(self):
        for score in (-2, -1, -0.5, 0, 0.6, 1.155, 1.5, 2, 3):
            probs = shadow.distribution(score)
            self.assertAlmostEqual(sum(probs), 1.0, places=9)
            self.assertTrue(all(p > 0 for p in probs))

    def test_seed_forecast_matches_assessment(self):
        fc = shadow.forecast(shadow.SEED_SCORES)
        self.assertAlmostEqual(fc["weighted_score"], 1.155, places=3)
        self.assertAlmostEqual(fc["expected_seconds"], 82.3, delta=0.2)
        self.assertEqual(fc["most_likely"]["bucket"], "80")
        self.assertAlmostEqual(fc["direction"]["hold"], 0.25, delta=0.02)
        self.assertAlmostEqual(fc["direction"]["closer"], 0.70, delta=0.02)
        self.assertAlmostEqual(fc["direction"]["back"], 0.05, delta=0.02)

    def test_expected_seconds_fall_as_score_worsens(self):
        expected = []
        for s in (-1, -0.5, 0, 0.6, 1.155, 1.6, 2):
            scores = {d: s for d in shadow.DOMAINS}
            expected.append(shadow.forecast(scores)["expected_seconds"])
        self.assertEqual(expected, sorted(expected, reverse=True))

    def test_neutral_year_mostly_holds(self):
        fc = shadow.forecast({d: 0.0 for d in shadow.DOMAINS})
        self.assertEqual(fc["most_likely"]["bucket"], "hold")
        self.assertGreater(fc["direction"]["hold"], 0.5)


class TestApplyEvidence(unittest.TestCase):
    def setUp(self):
        self.state = shadow.seed_state()

    def test_no_cite_no_move(self):
        evidence = {"domains": {"nuclear": {"delta": 0.15, "cites": []}}}
        scores, applied = shadow.apply_evidence(self.state, evidence, {1, 2, 3})
        self.assertEqual(scores["nuclear"], self.state["scores"]["nuclear"])
        self.assertEqual(applied["nuclear"]["delta"], 0.0)

    def test_invalid_cite_no_move(self):
        evidence = {"domains": {"nuclear": {"delta": 0.15, "cites": [99]}}}
        scores, _ = shadow.apply_evidence(self.state, evidence, {1, 2, 3})
        self.assertEqual(scores["nuclear"], self.state["scores"]["nuclear"])

    def test_delta_clamped_per_domain(self):
        evidence = {"domains": {"bio": {"delta": 5.0, "cites": [1]}}}
        scores, applied = shadow.apply_evidence(self.state, evidence, {1})
        self.assertLessEqual(applied["bio"]["delta"], shadow.MAX_DAILY_DELTA)
        self.assertLessEqual(scores["bio"] - self.state["scores"]["bio"],
                             shadow.MAX_DAILY_DELTA + 1e-9)

    def test_weighted_daily_cap(self):
        evidence = {"domains": {d: {"delta": 0.15, "cites": [1]}
                                for d in shadow.DOMAINS}}
        scores, _ = shadow.apply_evidence(self.state, evidence, {1})
        move = shadow.weighted_score(scores) - shadow.weighted_score(self.state["scores"])
        self.assertLessEqual(move, shadow.MAX_DAILY_WEIGHTED + 1e-9)

    def test_scores_stay_in_range(self):
        self.state["scores"] = {d: 1.95 for d in shadow.DOMAINS}
        evidence = {"domains": {d: {"delta": 0.15, "cites": [1]}
                                for d in shadow.DOMAINS}}
        scores, _ = shadow.apply_evidence(self.state, evidence, {1})
        self.assertTrue(all(v <= 2.0 for v in scores.values()))

    def test_garbage_evidence_is_safe(self):
        for evidence in (None, {}, {"domains": None},
                         {"domains": {"nuclear": {"delta": "lots", "cites": "x"}}}):
            scores, _ = shadow.apply_evidence(self.state, evidence, {1})
            self.assertEqual(scores, self.state["scores"])


if __name__ == "__main__":
    unittest.main()
