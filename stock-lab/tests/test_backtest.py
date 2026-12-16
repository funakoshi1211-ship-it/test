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

    def test_cli_same_day_random_when_universe_defined(self):
        prices = self.make_prices()
        strat = """
import pandas as pd
from lab.backtest import Rules
RULES = Rules()
def signals(prices):
    rows = [(c, df.index[i], df.index[i - 1]) for c, df in prices.items() for i in range(30, 380, 25)]
    return pd.DataFrame(rows, columns=["code", "date", "universe_date"])
def universe(prices):
    return {c: pd.Series(True, index=df.index) for c, df in prices.items()}
"""
        with tempfile.TemporaryDirectory() as d:
            for code, df in prices.items():
                df.rename_axis("date").reset_index().to_csv(os.path.join(d, f"{code}.csv"), index=False)
            sp = os.path.join(d, "strat.py")
            with open(sp, "w") as f:
                f.write(strat)
            out_csv = os.path.join(d, "trades.csv")
            out = subprocess.run([sys.executable, "-m", "lab.run", sp, "--data", d, "--split", "2025-01-01",
                                  "--random-n", "50", "--same-day-n", "4", "--trades-out", out_csv],
                                 cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("同じ日のランダム", out.stdout)
            t = pd.read_csv(out_csv, parse_dates=["signal_date"])
            main = t[t["group"] == "main"]
            sd = t[t["group"] == "random_same_day"]
            self.assertEqual(len(sd), 4 * len(main))
            self.assertEqual(set(sd["signal_date"]), set(main["signal_date"]))


class SameDayRandomTest(unittest.TestCase):
    def make_prices(self):
        return EndToEndTest().make_prices()

    def test_picks_only_same_day_and_eligible(self):
        from lab.backtest import same_day_random
        prices = self.make_prices()
        codes = list(prices)
        idx = prices[codes[0]].index
        d1, d2 = idx[50], idx[200]
        # d1 では codes[1] だけ、d2 では codes[2] だけが対象銘柄
        eligible = {c: pd.Series(False, index=prices[c].index) for c in codes}
        eligible[codes[1]][d1] = True
        eligible[codes[2]][d2] = True
        sig = pd.DataFrame({"code": [codes[0], codes[0]], "date": [d1, d2]})
        r = same_day_random(sig, prices, Rules(), eligible, per_signal=7, seed=0)
        self.assertEqual(len(r), 14)
        self.assertTrue((r.loc[r["sig_id"] == 0, "code"] == codes[1]).all())
        self.assertTrue((r.loc[r["sig_id"] == 1, "code"] == codes[2]).all())
        self.assertTrue((r.loc[r["sig_id"] == 0, "signal_date"] == d1).all())
        self.assertTrue((r.loc[r["sig_id"] == 1, "entry_date"] == idx[201]).all())

    def test_universe_date_is_used_for_eligibility(self):
        from lab.backtest import same_day_random
        prices = self.make_prices()
        codes = list(prices)
        idx = prices[codes[0]].index
        ud, d = idx[100], idx[103]
        eligible = {c: pd.Series(False, index=prices[c].index) for c in codes}
        eligible[codes[1]][ud] = True   # 判定日に対象
        eligible[codes[2]][d] = True    # シグナル日に対象（判定日ではない）
        sig = pd.DataFrame({"code": [codes[0]], "date": [d], "universe_date": [ud]})
        r = same_day_random(sig, prices, Rules(), eligible, per_signal=20, seed=1)
        self.assertEqual(set(r["code"]), {codes[1]})
        self.assertTrue((r["signal_date"] == d).all())
        self.assertTrue((r["entry_date"] == idx[104]).all())

    def test_no_eligible_stock_gives_no_random_trade(self):
        from lab.backtest import same_day_random
        prices = self.make_prices()
        eligible = {c: pd.Series(False, index=df.index) for c, df in prices.items()}
        sig = pd.DataFrame({"code": ["1001"], "date": [prices["1001"].index[10]]})
        r = same_day_random(sig, prices, Rules(), eligible, per_signal=5)
        self.assertEqual(len(r), 0)

    def test_same_seed_same_result(self):
        from lab.backtest import same_day_random
        prices = self.make_prices()
        eligible = {c: pd.Series(True, index=df.index) for c, df in prices.items()}
        sig = pd.DataFrame({"code": ["1001"] * 3, "date": prices["1001"].index[[10, 20, 30]]})
        a = same_day_random(sig, prices, Rules(), eligible, per_signal=10, seed=5)
        b = same_day_random(sig, prices, Rules(), eligible, per_signal=10, seed=5)
        pd.testing.assert_frame_equal(a, b)

    def test_cluster_diff_ci(self):
        from lab.backtest import cluster_diff_ci
        d = pd.bdate_range("2025-01-06", periods=60)
        a = pd.DataFrame({"signal_date": d, "ret": np.linspace(-0.05, 0.10, 60)})
        b = a.assign(ret=a["ret"] - 0.01)
        diff, lo, hi = cluster_diff_ci(a, b)
        self.assertAlmostEqual(diff, 0.01)
        # 同じ週の組で抜き出すので、どの抽出でも差はちょうど 0.01
        self.assertAlmostEqual(lo, 0.01)
        self.assertAlmostEqual(hi, 0.01)
        c = pd.DataFrame({"signal_date": d, "ret": np.random.default_rng(0).normal(0, 0.05, 60)})
        diff, lo, hi = cluster_diff_ci(a, c)
        self.assertLessEqual(lo, diff)
        self.assertGreaterEqual(hi, diff)


class EventsTest(unittest.TestCase):
    def test_reaction_day_rules(self):
        from lab.events import reaction_pos, timing_of
        idx = pd.DatetimeIndex(["2024-10-31", "2024-11-01", "2024-11-05", "2024-11-06"])
        cal = set(idx)
        # 2024-11-01（延長前）15:00 は引け後 → 翌営業日
        t = timing_of(pd.Timestamp("2024-11-01"), "15:00:00", cal)
        self.assertEqual(t, "引け後")
        self.assertEqual(idx[reaction_pos(idx, pd.Timestamp("2024-11-01"), t)], pd.Timestamp("2024-11-05"))
        # 2024-11-05（延長後）15:00 は取引時間中 → 当日
        t = timing_of(pd.Timestamp("2024-11-05"), "15:00:00", cal)
        self.assertEqual(t, "取引時間中")
        self.assertEqual(idx[reaction_pos(idx, pd.Timestamp("2024-11-05"), t)], pd.Timestamp("2024-11-05"))
        # 寄り前は当日、非営業日は次の足
        t = timing_of(pd.Timestamp("2024-11-06"), "08:00:00", cal)
        self.assertEqual(t, "寄り前")
        self.assertEqual(idx[reaction_pos(idx, pd.Timestamp("2024-11-06"), t)], pd.Timestamp("2024-11-06"))
        t = timing_of(pd.Timestamp("2024-11-03"), "15:30:00", cal)
        self.assertEqual(t, "非営業日")
        self.assertEqual(idx[reaction_pos(idx, pd.Timestamp("2024-11-03"), t)], pd.Timestamp("2024-11-05"))

    def test_truncate_prices_drops_future(self):
        from lab.events import truncate_prices
        df = frame([(1, 1, 1, 1)] * 5, start="2026-09-16")
        out = truncate_prices({"a": df, "b": df[df.index > "2026-09-20"]}, "2026-09-18")
        self.assertEqual(list(out), ["a"])
        self.assertEqual(out["a"].index.max(), pd.Timestamp("2026-09-18"))


if __name__ == "__main__":
    unittest.main()
