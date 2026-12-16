import os
import subprocess
import sys
import tempfile
import unittest

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from lab.backtest import Rules, metrics, random_baseline, run_backtest, simulate_trade, split  # noqa: E402


def frame(rows, start="2026-11-02"):
    """rows: [(open, high, low, close), ...] を営業日の日足にする。"""
    idx = pd.bdate_range(start, periods=len(rows))
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx, dtype=float)
    df["volume"] = 1000.0
    return df


NO_COST = dict(cost_pct=0.0)


class SimulateTradeTest(unittest.TestCase):
    def test_buys_at_next_open_not_signal_close(self):
        df = frame([(100, 101, 99, 100), (105, 106, 104, 105), (105, 106, 104, 105)])
        t = simulate_trade(df, df.index[0], Rules(stop_pct=None, take_profit_pct=None, partial_tp_pct=None,
                                                 trail_ma=None, max_hold_days=2, **NO_COST))
        self.assertEqual(t["entry_date"], df.index[1])
        self.assertEqual(t["entry_price"], 105)

    def test_gap_down_stop_fills_at_open(self):
        # スズデンの例：買値3,735、翌日安値3,490（損切りライン3,436の手前）、翌々日3,215で寄り付き
        df = frame([(3700, 3800, 3650, 3735), (3735, 3830, 3650, 3735), (3705, 3705, 3490, 3565),
                    (3215, 3420, 3075, 3370)])
        t = simulate_trade(df, df.index[0], Rules(**NO_COST))
        self.assertAlmostEqual(t["ret"], 3215 / 3735 - 1)
        self.assertIn("窓開け損切り", t["exit_reason"])

    def test_intraday_stop_fills_at_stop_price(self):
        df = frame([(100, 100, 100, 100), (100, 101, 99, 100), (99, 99, 90, 95)])
        t = simulate_trade(df, df.index[0], Rules(**NO_COST))
        self.assertAlmostEqual(t["ret"], -0.08)
        self.assertEqual(t["exit_reason"], "損切り")

    def test_partial_take_profit_then_moving_average_exit(self):
        # 四電工の例に近い形：+10%で半分利確、その後5日線割れで残りを売る
        rows = [(100, 100, 100, 100)] * 5 + [(100, 101, 99, 100), (103, 105, 102, 104), (106, 111, 105, 110),
                                             (110, 112, 109, 111), (108, 108, 101, 102)]
        df = frame(rows)
        t = simulate_trade(df, df.index[4], Rules(**NO_COST))
        ma5_last = np.mean([104, 110, 111, 102, 100])  # 最終日の5日平均（終値ベース）
        self.assertLess(102, ma5_last)
        self.assertAlmostEqual(t["ret"], 0.5 * 0.10 + 0.5 * (102 / 100 - 1))
        self.assertEqual(t["exit_reason"], "一部利確 → 移動平均割れ")

    def test_stop_wins_when_both_touched_same_day(self):
        df = frame([(100, 100, 100, 100), (100, 101, 99, 100), (100, 125, 90, 100)])
        t = simulate_trade(df, df.index[0], Rules(**NO_COST))
        self.assertAlmostEqual(t["ret"], -0.08)

    def test_gap_up_take_profit_fills_at_open(self):
        df = frame([(100, 100, 100, 100), (100, 101, 99, 100), (130, 131, 129, 130)])
        t = simulate_trade(df, df.index[0], Rules(partial_tp_pct=None, **NO_COST))
        self.assertAlmostEqual(t["ret"], 0.30)

    def test_time_stop_and_cost(self):
        df = frame([(100, 100, 100, 100)] + [(100, 101, 99, 101)] * 5)
        t = simulate_trade(df, df.index[0], Rules(max_hold_days=3, cost_pct=0.002))
        self.assertEqual(t["hold_days"], 3)
        self.assertAlmostEqual(t["ret"], 0.01 - 0.002)
        self.assertEqual(t["exit_reason"], "時間切れ")

    def test_open_position_marked_at_last_close(self):
        df = frame([(100, 100, 100, 100), (100, 101, 99, 100), (100, 103, 99, 102)])
        t = simulate_trade(df, df.index[0], Rules(**NO_COST))
        self.assertTrue(t["open"])
        self.assertAlmostEqual(t["ret"], 0.02)

    def test_signal_on_last_day_is_skipped(self):
        df = frame([(100, 100, 100, 100), (100, 101, 99, 100)])
        self.assertIsNone(simulate_trade(df, df.index[-1], Rules()))


class MetricsTest(unittest.TestCase):
    def test_expectancy_and_win_rate(self):
        trades = pd.DataFrame({"ret": [0.10, 0.10, -0.08, -0.08], "hold_days": [5] * 4, "open": [False] * 4,
                               "exit_date": pd.bdate_range("2026-01-01", periods=4)})
        m = metrics(trades)
        self.assertEqual(m["件数"], 4)
        self.assertAlmostEqual(m["勝率"], 0.5)
        self.assertAlmostEqual(m["期待値"], 0.01)
        self.assertAlmostEqual(m["PF"], 0.20 / 0.16)
        # 毎回資金の10%：1.01 × 1.01 → 0.992 × 0.992 の下落
        self.assertAlmostEqual(m["最大DD"], 0.992 * 0.992 - 1)
        self.assertEqual(m["最大連敗"], 2)

    def test_high_win_rate_can_have_negative_expectancy(self):
        # 勝率80%でも、まれな大負けで期待値はマイナスになりうる
        rets = [0.02] * 8 + [-0.15] * 2
        trades = pd.DataFrame({"ret": rets, "hold_days": [5] * 10, "open": [False] * 10,
                               "exit_date": pd.bdate_range("2026-01-01", periods=10)})
        m = metrics(trades)
        self.assertAlmostEqual(m["勝率"], 0.8)
        self.assertLess(m["期待値"], 0)


class EndToEndTest(unittest.TestCase):
    def make_prices(self):
        rng = np.random.default_rng(42)
        prices = {}
        for code in ["1001", "1002", "1003"]:
            close = 1000 * np.exp(np.cumsum(rng.normal(0, 0.02, 400)))
            open_ = close * (1 + rng.normal(0, 0.005, 400))
            high = np.maximum(open_, close) * 1.01
            low = np.minimum(open_, close) * 0.99
            idx = pd.bdate_range("2024-01-01", periods=400)
            prices[code] = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                                         "volume": rng.integers(1000, 5000, 400).astype(float)}, index=idx)
        return prices

    def test_run_backtest_split_and_random(self):
        prices = self.make_prices()
        sig = pd.DataFrame([(c, prices[c].index[i]) for c in prices for i in range(10, 390, 20)],
                           columns=["code", "date"])
        trades = run_backtest(sig, prices, Rules())
        self.assertEqual(len(trades), len(sig))
        is_t, oos_t = split(trades, "2025-01-01")
        self.assertEqual(len(is_t) + len(oos_t), len(trades))
        self.assertTrue((oos_t["signal_date"] >= pd.Timestamp("2025-01-01")).all())
        rand = random_baseline(prices, 50, Rules(), seed=3)
        self.assertGreater(len(rand), 40)

    def test_random_baseline_respects_eligible(self):
        prices = self.make_prices()
        codes = list(prices)
        allowed = codes[0]
        idx = prices[allowed].index
        eligible = {c: pd.Series(c == allowed, index=prices[c].index) for c in codes}
        eligible[allowed] = pd.Series(idx >= idx[300], index=idx)
        rand = random_baseline(prices, 30, Rules(), seed=1, eligible=eligible)
        self.assertEqual(len(rand), 30)
        self.assertTrue((rand["code"] == allowed).all())
        self.assertTrue((rand["signal_date"] >= idx[300]).all())

    def test_cluster_ci_contains_mean(self):
        from lab.backtest import cluster_ci
        prices = self.make_prices()
        sig = pd.DataFrame([(c, prices[c].index[i]) for c in prices for i in range(10, 390, 7)],
                           columns=["code", "date"])
        trades = run_backtest(sig, prices, Rules())
        lo, hi = cluster_ci(trades)
        self.assertLessEqual(lo, trades["ret"].mean())
        self.assertGreaterEqual(hi, trades["ret"].mean())

    def test_cli_runs_on_csv_files(self):
        prices = self.make_prices()
        with tempfile.TemporaryDirectory() as d:
            for code, df in prices.items():
                df.rename_axis("date").reset_index().to_csv(os.path.join(d, f"{code}.csv"), index=False)
            out = subprocess.run([sys.executable, "-m", "lab.run", "strategies/example_breakout.py",
                                  "--data", d, "--split", "2025-01-01", "--random-n", "100"],
                                 cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("検証期間", out.stdout)
            self.assertIn("ランダム", out.stdout)


if __name__ == "__main__":
    unittest.main()
