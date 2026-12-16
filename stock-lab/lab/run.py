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

import os

import numpy as np

from lab.backtest import (cluster_ci, cluster_diff_ci, load_prices, metrics, random_baseline, run_backtest,
                          same_day_random, split)
from lab.events import DATA_END, truncate_prices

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


def diff_ci(a: pd.DataFrame, b: pd.DataFrame, n_boot: int = 2000, seed: int = 0) -> tuple[float, float, float]:
    """期待値の差（a - b）と、その95%信頼区間（それぞれ独立に復元抽出）。"""
    ra, rb = a["ret"].to_numpy(), b["ret"].to_numpy()
    if len(ra) == 0 or len(rb) == 0:
        return float("nan"), float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    d = rng.choice(ra, (n_boot, len(ra))).mean(1) - rng.choice(rb, (n_boot, len(rb))).mean(1)
    lo, hi = np.percentile(d, [2.5, 97.5])
    return float(ra.mean() - rb.mean()), float(lo), float(hi)


def breakdown(trades: pd.DataFrame, key) -> str:
    g = trades.groupby(key)["ret"]
    out = pd.DataFrame({"件数": g.count(), "期待値": g.mean(), "勝率": g.apply(lambda s: (s > 0).mean()),
                        "中央値": g.median()})
    return out.to_string(float_format=lambda x: f"{x:.4f}")


def regime(prices: dict[str, pd.DataFrame], index_code: str = "1321", ma: int = 25) -> pd.Series | None:
    """指数（既定は日経225連動ETF 1321）の終値が25日移動平均より上か。"""
    if index_code not in prices:
        return None
    c = prices[index_code]["close"]
    m = c.rolling(ma).mean()
    return pd.Series(np.where(m.isna(), "不明", np.where(c > m, "指数>25日線", "指数<=25日線")), index=c.index)


def concentration(trades: pd.DataFrame) -> str:
    r = trades["ret"].sort_values(ascending=False)
    if len(r) < 10:
        return "（件数が少ないため省略）"
    k = max(1, int(round(len(r) * 0.05)))
    return (f"中央値 {r.median() * 100:+.2f}% / 上位5件を除いた期待値 {r.iloc[5:].mean() * 100:+.2f}% / "
            f"上位5%（{k}件）を除いた期待値 {r.iloc[k:].mean() * 100:+.2f}% / "
            f"上位5%の利益合計が全損益合計に占める割合 {r.iloc[:k].sum() / r.sum() * 100:.0f}%"
            if r.sum() != 0 else f"中央値 {r.median() * 100:+.2f}%")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("strategy")
    ap.add_argument("--data", default="data/prices", help="株価CSVのフォルダ（data を渡すと data/prices を使う）")
    ap.add_argument("--split", required=True, help="学習期間と検証期間の境目（YYYY-MM-DD）")
    ap.add_argument("--random-n", type=int, default=2000)
    ap.add_argument("--same-day-n", type=int, default=30,
                    help="同じ日のランダム: シグナル1件あたりの件数（仮説ファイルに universe がある場合だけ）")
    ap.add_argument("--end", default=str(DATA_END.date()),
                    help="この日より後の株価は使わない（既定は研究ルールの最終日。none で無効）")
    ap.add_argument("--trades-out", help="全取引をCSVで保存するパス（比較対象・ランダムも group 列つきで保存）")
    args = ap.parse_args()

    data_dir = args.data
    if os.path.isdir(os.path.join(data_dir, "prices")):
        data_dir = os.path.join(data_dir, "prices")
    strat = load_strategy(args.strategy)
    prices = load_prices(data_dir)
    if args.end and args.end.lower() != "none":
        prices = truncate_prices(prices, args.end)
    sig = strat.signals(prices)
    sig = sig.assign(code=sig["code"].astype(str), date=pd.to_datetime(sig["date"]))
    if "universe_date" in sig:
        sig["universe_date"] = pd.to_datetime(sig["universe_date"])
    trades = run_backtest(sig, prices, strat.RULES)
    is_t, oos_t = split(trades, args.split)
    eligible = strat.universe(prices) if hasattr(strat, "universe") else None
    rand = random_baseline(prices, args.random_n, strat.RULES, start=args.split, seed=1, eligible=eligible)
    rand_all = random_baseline(prices, args.random_n, strat.RULES, seed=2, eligible=eligible)
    rlabel = "ランダム" + ("(対象銘柄)" if eligible is not None else "")

    print(f"# {args.strategy}")
    print(f"- 売り方: {strat.RULES.describe()}")
    print(f"- 銘柄数: {len(prices)} / シグナル数: {len(sig)} / 取引数: {len(trades)} / 境目: {args.split}")
    print()
    print(table({"学習期間": metrics(is_t), "検証期間": metrics(oos_t), "合計": metrics(trades),
                 f"{rlabel}検証期間": metrics(rand), f"{rlabel}全期間": metrics(rand_all)}))
    print()
    print("## 期待値の95%信頼区間（週ごとにまとめたブートストラップ。同じ時期の取引の相関を考慮）")
    for name, t in [("学習期間", is_t), ("検証期間", oos_t), ("合計", trades)]:
        lo, hi = cluster_ci(t)
        print(f"- {name}: {lo * 100:+.2f}% 〜 {hi * 100:+.2f}%")
    print()
    print(f"## ランダムとの差（検証期間）: " + "期待値の差 {:+.2f}%（95%CI {:+.2f}% 〜 {:+.2f}%）".format(
        *[x * 100 for x in diff_ci(oos_t, rand)]))

    saved = [trades.assign(group="main"), rand.assign(group="random_oos"), rand_all.assign(group="random_all")]
    if eligible is not None and len(sig):
        sd = same_day_random(sig, prices, strat.RULES, eligible, per_signal=args.same_day_n, seed=3)
        sd_is, sd_oos = split(sd, args.split)
        saved.append(sd.assign(group="random_same_day"))
        udate = "対象銘柄の判定日 = " + ("シグナルの universe_date 列" if "universe_date" in sig else "シグナル日")
        print()
        print(f"## 同じ日のランダム（シグナル1件につき{args.same_day_n}件、同じ対象銘柄の条件、同じ売り方。{udate}）")
        print(table({"学習期間": metrics(sd_is), "検証期間": metrics(sd_oos), "合計": metrics(sd)}))
        for pname, a, b in [("学習期間", is_t, sd_is), ("検証期間", oos_t, sd_oos), ("合計", trades, sd)]:
            print(f"- 主結果 - 同じ日のランダム（{pname}）: " +
                  "{:+.2f}%（95%CI 週ごとにまとめたブートストラップ {:+.2f}% 〜 {:+.2f}%）".format(
                      *[x * 100 for x in cluster_diff_ci(a, b)]) +
                  " / 1件ずつ {:+.2f}% 〜 {:+.2f}%".format(*[x * 100 for x in diff_ci(a, b)[1:]]))
    comps = getattr(strat, "COMPARISONS", {})
    for name, fn in comps.items():
        cs = fn(prices)
        cs = cs.assign(code=cs["code"].astype(str), date=pd.to_datetime(cs["date"]))
        ct = run_backtest(cs, prices, strat.RULES)
        c_is, c_oos = split(ct, args.split)
        saved.append(ct.assign(group=name))
        print()
        print(f"## {name}")
        print(table({"学習期間": metrics(c_is), "検証期間": metrics(c_oos), "合計": metrics(ct)}))
        for pname, a, b in [("学習期間", is_t, c_is), ("検証期間", oos_t, c_oos), ("合計", trades, ct)]:
            print(f"- 主結果との差（{pname}, 主 - これ）: " + "{:+.2f}%（95%CI {:+.2f}% 〜 {:+.2f}%）".format(
                *[x * 100 for x in diff_ci(a, b)]))
        if len(ct):
            reg = regime(prices)
            if reg is not None:
                print(breakdown(ct.assign(期間=np.where(ct["signal_date"] < pd.Timestamp(args.split), "学習", "検証")),
                                ["期間", ct["signal_date"].map(reg).rename("局面")]))

    if len(trades):
        print()
        print("## 決済理由の内訳（主結果）")
        print(trades["exit_reason"].value_counts().to_string())
        per0 = pd.Series(np.where(trades["signal_date"] < pd.Timestamp(args.split), "学習", "検証"),
                         index=trades.index, name="期間")
        print(breakdown(trades, [per0, trades["exit_reason"].rename("決済理由")]))
        print()
        print("## 年別（主結果）")
        print(breakdown(trades, trades["signal_date"].dt.year.rename("年")))
        print()
        print("## 四半期別（主結果、シグナル日）")
        print(breakdown(trades, trades["signal_date"].dt.to_period("Q").rename("四半期")))
        reg = regime(prices)
        if reg is not None:
            per = pd.Series(np.where(trades["signal_date"] < pd.Timestamp(args.split), "学習", "検証"),
                            index=trades.index, name="期間")
            print()
            print("## 相場局面別（主結果。シグナル日に 1321 の終値が25日線より上か）")
            print(breakdown(trades, trades["signal_date"].map(reg).rename("局面")))
            print(breakdown(trades, [per, trades["signal_date"].map(reg).rename("局面")]))
            print()
            print("## 相場局面別（ランダム・対象銘柄・全期間）")
            print(breakdown(rand_all, rand_all["signal_date"].map(reg).rename("局面")))
        print()
        print("## 少数の大勝ちへの依存（主結果）")
        for name, t in [("学習期間", is_t), ("検証期間", oos_t), ("合計", trades)]:
            print(f"- {name}: {concentration(t)}")
    if args.trades_out:
        pd.concat(saved, ignore_index=True).to_csv(args.trades_out, index=False)


if __name__ == "__main__":
    main()
