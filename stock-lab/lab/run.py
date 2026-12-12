"""仮説ファイルを読み込んでバックテストし、結果を表示する。

使い方:
  python3 -m lab.run strategies/example_breakout.py --data data/prices --split 2024-01-01

仮説ファイルには次を定義する:
  RULES: Rules           売り方
  signals(prices) -> DataFrame[code, date]   買うシグナル（シグナル日の終値までの情報だけを使う）
"""
from __future__ import annotations

import argparse
import importlib.util
import math

import pandas as pd

from lab.backtest import load_prices, metrics, random_baseline, run_backtest, split

ORDER = ["件数", "勝率", "平均利益", "平均損失", "損益比", "期待値", "期待値95%下限", "期待値95%上限",
         "PF", "最大連敗", "最大DD", "平均保有日数", "保有中"]
LABEL = {"最大DD": "最大DD（毎回資金の10%）"}
PCT = {"勝率", "平均利益", "平均損失", "期待値", "期待値95%下限", "期待値95%上限", "最大DD"}


def load_strategy(path: str):
    spec = importlib.util.spec_from_file_location("strategy", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fmt(key: str, v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return "-"
    if key in PCT:
        return f"{v * 100:+.2f}%" if key != "勝率" else f"{v * 100:.1f}%"
    if isinstance(v, float):
        return f"{v:.2f}"
    return str(v)


def table(results: dict[str, dict]) -> str:
    names = list(results)
    lines = ["| 指標 | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for k in ORDER:
        lines.append(f"| {LABEL.get(k, k)} | " + " | ".join(fmt(k, results[n].get(k)) for n in names) + " |")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("strategy")
    ap.add_argument("--data", default="data/prices")
    ap.add_argument("--split", required=True, help="学習期間と検証期間の境目（YYYY-MM-DD）")
    ap.add_argument("--random-n", type=int, default=2000)
    ap.add_argument("--trades-out", help="全取引をCSVで保存するパス")
    args = ap.parse_args()

    strat = load_strategy(args.strategy)
    prices = load_prices(args.data)
    sig = strat.signals(prices)
    sig = sig.assign(code=sig["code"].astype(str), date=pd.to_datetime(sig["date"]))
    trades = run_backtest(sig, prices, strat.RULES)
    is_t, oos_t = split(trades, args.split)
    rand = random_baseline(prices, args.random_n, strat.RULES, start=args.split, seed=1)

    print(f"# {args.strategy}")
    print(f"- 売り方: {strat.RULES.describe()}")
    print(f"- 銘柄数: {len(prices)} / シグナル数: {len(sig)} / 取引数: {len(trades)} / 境目: {args.split}")
    print()
    print(table({"学習期間": metrics(is_t), "検証期間": metrics(oos_t), "合計": metrics(trades),
                 "ランダム(検証期間)": metrics(rand)}))
    if len(trades):
        print()
        print("## 決済理由の内訳")
        print(trades["exit_reason"].value_counts().to_string())
        print()
        print("## 年別")
        by_year = trades.groupby(trades["signal_date"].dt.year)["ret"].agg(["count", "mean", lambda s: (s > 0).mean()])
        by_year.columns = ["件数", "期待値", "勝率"]
        print(by_year.to_string(float_format=lambda x: f"{x:.3f}"))
    if args.trades_out:
        trades.to_csv(args.trades_out, index=False)


if __name__ == "__main__":
    main()
