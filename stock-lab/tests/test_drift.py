import os
import sys
import unittest

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from lab.drift import benchmark  # noqa: E402


class BenchmarkTest(unittest.TestCase):
    def test_mean_over_eligible_on_day_before_reaction(self):
        T, K = 8, 3
        O = np.full((T, K), 100.0)
        C = np.full((T, K), 100.0)
        E = np.zeros((T, K), dtype=bool)
        # 反応日 ci=2、判定日 ci-1=1 に銘柄0と1が対象。寄り ci+1=3、N=2 なら売り ci+2=4
        E[1, 0] = E[1, 1] = True
        E[2, 2] = True          # 反応日に対象でも、判定日でなければ入らない
        C[4, 0], C[4, 1], C[4, 2] = 110.0, 90.0, 200.0
        O[3, 1] = 90.0          # 銘柄1は 90 で寄って 90 で終わる → 0%
        b = benchmark(O, C, E, 2)
        self.assertAlmostEqual(b[2], (0.10 + 0.0) / 2)

    def test_missing_bar_is_excluded(self):
        T, K = 6, 2
        O = np.full((T, K), 100.0)
        C = np.full((T, K), 100.0)
        E = np.ones((T, K), dtype=bool)
        C[3, 1] = np.nan
        C[3, 0] = 105.0
        b = benchmark(O, C, E, 1)  # ci=2: 寄り3 → 終値3（N=1）
        self.assertAlmostEqual(b[2], 0.05)
        self.assertTrue(np.isnan(b[T - 1]))


if __name__ == "__main__":
    unittest.main()
