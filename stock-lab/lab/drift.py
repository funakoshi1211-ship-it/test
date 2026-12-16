"""H-005: 決算後ドリフトの測定（基準線。売買ルールではない）。仮説カード: research/hypotheses.md

使い方:
  python3 -m lab.drift --data data --out data/h005_events.csv

カードの定義（変えない）:
- 対象イベント: doc_type に FinancialStatements を含む開示。同じ銘柄で反応日が同じものは1件にまとめる（最初の開示を残す）。
- 反応日: lab/events.py（H-001 と同じ。取引時間中の発表は発表日当日）。
- 対象銘柄: 反応日の前の足（その銘柄）で、時価総額300億〜3,000億円、その日までの20日平均売買代金1億円以上。
- 反応日リターン = 反応日の終値 / 前の足の終値 - 1。5分位の境目は学習期間（反応日 < 2026-01-01）のイベントだけで決める。
  Q1: r < p20、Q2: p20 <= r < p40、…、Q5: r >= p80。
- 買い = 反応日の翌営業日（1321 の取引日）の寄り付き、売り = N 営業日目の終値（寄りの日 = 1日目）。N = 5, 20, 60。
  その日に足がない銘柄（寄りの日か売りの日）はその N から除く。売りの日がデータの最終日より後なら除く。
- 超過リターン = リターン - 同じ寄りの日に買い同じ日の終値で売った、対象銘柄全体の単純平均。
  対象銘柄全体 = 反応日の前営業日（1321 の取引日）に対象銘柄の条件を満たす全銘柄（イベントの銘柄を含む）。
- 損切り・利確・コストなし。学習・検証は反応日で分ける。
- 95%CI は反応日の週ごとにまとめたブートストラップ。
"""
from __future__ import annotations

import argparse
import os

import numpy as np
import pandas as pd

from lab.backtest import cluster_ci, cluster_diff_ci, load_prices
from lab.events import (DATA_END, SPLIT, load_earnings, market_calendar, reaction_pos, regime, timing_of,
                        truncate_prices, universe_mask)

NS = (5, 20, 60)
MAIN_N = 20
N_BOOT = 5000
QS = ["Q1", "Q2", "Q3", "Q4", "Q5"]


def build_panels(prices: dict[str, pd.DataFrame], cal: pd.DatetimeIndex):
    codes = sorted(prices)
    O = np.full((len(cal), len(codes)), np.nan)
    C = np.full((len(cal), len(codes)), np.nan)
    E = np.zeros((len(cal), len(codes)), dtype=bool)
    for j, code in enumerate(codes):
        df = prices[code].reindex(cal)
        O[:, j] = df["open"].to_numpy()
        C[:, j] = df["close"].to_numpy()
        E[:, j] = universe_mask(prices[code]).reindex(cal).fillna(False).to_numpy(dtype=bool)
    return codes, O, C, E


def benchmark(O, C, E, n: int) -> np.ndarray:
    """反応日のカレンダー位置 ci ごとの、対象銘柄全体の平均リターン（寄り ci+1 → 終値 ci+n、判定日 ci-1）。"""
    T = O.shape[0]
    out = np.full(T, np.nan)
    for ci in range(1, T - n):
        e = E[ci - 1]
        r = C[ci + n, e] / O[ci + 1, e] - 1
        r = r[np.isfinite(r)]
        if len(r):
            out[ci] = r.mean()
    return out


def build_events(prices, cal) -> tuple[pd.DataFrame, dict]:
    ev = load_earnings()
    ev = ev[ev["doc_type"].str.contains("FinancialStatements", na=False)]
    cal_set = set(cal)
    stats = {"決算短信": len(ev), "価格データなし": 0, "反応日なし(データ終了後)": 0, "前の足なし": 0,
             "同じ反応日の重複": 0, "対象外(時価総額・売買代金)": 0, "反応日が1321の取引日でない": 0}
    masks = {}
    rows, seen = [], set()
    for code, disc_date, disc_time in ev[["code", "disc_date", "disc_time"]].itertuples(index=False):
        df = prices.get(code)
        if df is None:
            stats["価格データなし"] += 1
            continue
        idx = df.index
        timing = timing_of(disc_date, disc_time, cal_set)
        pos = reaction_pos(idx, disc_date, timing)
        if pos >= len(idx):
            stats["反応日なし(データ終了後)"] += 1
            continue
        if pos == 0:
            stats["前の足なし"] += 1
            continue
        if (code, pos) in seen:
            stats["同じ反応日の重複"] += 1
            continue
        seen.add((code, pos))
        if code not in masks:
            masks[code] = universe_mask(df).to_numpy()
        if not masks[code][pos - 1]:
            stats["対象外(時価総額・売買代金)"] += 1
            continue
        rday = idx[pos]
        if rday not in cal_set:
            stats["反応日が1321の取引日でない"] += 1
            continue
        if timing == "取引時間中" and rday != disc_date:
            timing = "取引時間中(当日売買なし)"
        rows.append({"code": code, "disc_date": disc_date, "disc_time": disc_time, "timing": timing,
                     "prev_date": idx[pos - 1], "reaction_date": rday,
                     "react_ret": df["close"].iloc[pos] / df["close"].iloc[pos - 1] - 1})
    return pd.DataFrame(rows), stats


def measure(prices, out_path: str | None = None):
    prices = truncate_prices(prices, DATA_END)
    cal = market_calendar(prices)
    codes, O, C, E = build_panels(prices, cal)
    col = {c: j for j, c in enumerate(codes)}
    ev, stats = build_events(prices, cal)
    ci = cal.get_indexer(ev["reaction_date"])
    ev["period"] = np.where(ev["reaction_date"] < SPLIT, "学習", "検証")
    train = ev.loc[ev["period"] == "学習", "react_ret"].to_numpy()
    cuts = np.percentile(train, [20, 40, 60, 80])
    ev["q"] = np.array(QS)[np.searchsorted(cuts, ev["react_ret"].to_numpy(), side="right")]
    j = ev["code"].map(col).to_numpy()
    T = len(cal)
    for n in NS:
        bench = benchmark(O, C, E, n)
        entry_i, exit_i = ci + 1, ci + n
        ok = exit_i < T
        e_i, x_i = np.where(ok, entry_i, 0), np.where(ok, exit_i, 0)
        ret = C[x_i, j] / O[e_i, j] - 1
        ret = np.where(ok & np.isfinite(ret), ret, np.nan)
        ev[f"ret{n}"] = ret
        ev[f"bench{n}"] = np.where(ok, bench[ci], np.nan)
        ev[f"ex{n}"] = ev[f"ret{n}"] - ev[f"bench{n}"]
        ev[f"exit_date{n}"] = [cal[x] if o else pd.NaT for x, o in zip(exit_i, ok)]
    ev["entry_date"] = [cal[x] if x < T else pd.NaT for x in ci + 1]
    reg = regime(prices)
    ev["regime"] = ev["reaction_date"].map(reg) if reg is not None else "不明"
    ev["quarter"] = ev["reaction_date"].dt.to_period("Q").astype(str)
    if out_path:
        ev.to_csv(out_path, index=False)
    return ev, cuts, stats


def _frame(ev: pd.DataFrame, n: int) -> pd.DataFrame:
    d = ev[np.isfinite(ev[f"ex{n}"])]
    return pd.DataFrame({"signal_date": d["reaction_date"], "ret": d[f"ex{n}"], "raw": d[f"ret{n}"]})


def summarize(ev: pd.DataFrame, n: int, label: str) -> list[str]:
    lines = [f"### {label}: N={n}",
             "| 期間 | 分位 | 件数 | 超過 平均 | 95%CI（週ごと） | 超過 中央値 | 生リターン 平均 | 対象全体 平均 |",
             "|---|---|---|---|---|---|---|---|"]
    for per in ["学習", "検証", "合計"]:
        sub = ev if per == "合計" else ev[ev["period"] == per]
        for q in QS:
            f = _frame(sub[sub["q"] == q], n)
            if len(f) == 0:
                lines.append(f"| {per} | {q} | 0 | - | - | - | - | - |")
                continue
            lo, hi = cluster_ci(f, n_boot=N_BOOT)
            b = sub.loc[(sub["q"] == q) & np.isfinite(sub[f"ex{n}"]), f"bench{n}"].mean()
            lines.append(f"| {per} | {q} | {len(f)} | {f['ret'].mean()*100:+.2f}% | {lo*100:+.2f}% 〜 {hi*100:+.2f}% "
                         f"| {f['ret'].median()*100:+.2f}% | {f['raw'].mean()*100:+.2f}% | {b*100:+.2f}% |")
        f5, f1 = _frame(sub[sub["q"] == "Q5"], n), _frame(sub[sub["q"] == "Q1"], n)
        d, lo, hi = cluster_diff_ci(f5, f1, n_boot=N_BOOT)
        lines.append(f"| {per} | Q5-Q1 | {len(f5)}/{len(f1)} | {d*100:+.2f}% | {lo*100:+.2f}% 〜 {hi*100:+.2f}% | | | |")
    return lines


def by_group(ev: pd.DataFrame, key: str, n: int = MAIN_N) -> list[str]:
    lines = [f"| {key} | Q5 件数 | Q5 超過平均 | Q1 件数 | Q1 超過平均 | Q5-Q1 |", "|---|---|---|---|---|---|"]
    for k, g in ev.groupby(key):
        f5, f1 = _frame(g[g["q"] == "Q5"], n), _frame(g[g["q"] == "Q1"], n)
        m5 = f5["ret"].mean() if len(f5) else np.nan
        m1 = f1["ret"].mean() if len(f1) else np.nan
        lines.append(f"| {k} | {len(f5)} | {m5*100:+.2f}% | {len(f1)} | {m1*100:+.2f}% | {(m5-m1)*100:+.2f}% |")
    return lines


def judge(ev: pd.DataFrame) -> list[str]:
    oos = ev[ev["period"] == "検証"]
    f5 = _frame(oos[oos["q"] == "Q5"], MAIN_N)
    f1 = _frame(oos[oos["q"] == "Q1"], MAIN_N)
    lo, hi = cluster_ci(f5, n_boot=N_BOOT)
    d = f5["ret"].mean() - f1["ret"].mean()
    out = [f"- 検証期間 Q5 の件数（N=20）: {len(f5)}（30件未満なら判定できない）",
           f"- 基準1 Q5 の20日超過リターン平均 > +1.0%: {f5['ret'].mean()*100:+.2f}% → {'合格' if f5['ret'].mean() > 0.01 else '不合格'}",
           f"- 基準2 その95%CI下限 > 0: {lo*100:+.2f}% 〜 {hi*100:+.2f}% → {'合格' if lo > 0 else '不合格'}",
           f"- 基準3 Q5 - Q1 > 0: {d*100:+.2f}% → {'合格' if d > 0 else '不合格'}"]
    ok = len(f5) >= 30 and f5["ret"].mean() > 0.01 and lo > 0 and d > 0
    out.append(f"- 判定: {'ドリフトあり' if ok else ('判定できない' if len(f5) < 30 else 'ドリフトありではない')}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--out", help="イベント明細のCSV（data/ 以下に置く）")
    args = ap.parse_args()
    d = args.data
    if os.path.isdir(os.path.join(d, "prices")):
        d = os.path.join(d, "prices")
    prices = load_prices(d)
    ev, cuts, stats = measure(prices, args.out)
    print("# H-005 決算後ドリフトの測定")
    print(f"- 銘柄数 {len(prices)} / イベント {len(ev)}（学習 {(ev['period']=='学習').sum()}、検証 {(ev['period']=='検証').sum()}）")
    print(f"- 絞り込み: {stats}")
    print(f"- 反応日の時間帯: {ev['timing'].value_counts().to_dict()}")
    print(f"- 分位の境目（学習期間の反応日リターン 20/40/60/80%）: " + ", ".join(f"{c*100:+.2f}%" for c in cuts))
    print(f"- 反応日リターン 最小 {ev['react_ret'].min()*100:+.1f}% / 最大 {ev['react_ret'].max()*100:+.1f}%")
    print()
    print("## 判定（主指標 N=20、検証期間）")
    print("\n".join(judge(ev)))
    for n in NS:
        print()
        print("\n".join(summarize(ev, n, "分位別の超過リターン")))
    print()
    print("## 四半期別（反応日、N=20 の超過リターン）")
    print("\n".join(by_group(ev, "quarter")))
    print()
    print("## 局面別（反応日に 1321 が25日線より上か下か、N=20）")
    for per in ["学習", "検証"]:
        print(f"### {per}")
        print("\n".join(by_group(ev[ev["period"] == per], "regime")))
    print("### 合計")
    print("\n".join(by_group(ev, "regime")))
    print()
    print("## 反応日の時間帯別（N=20、合計）")
    print("\n".join(by_group(ev, "timing")))
    print()
    print("## 大勝ちへの依存（N=20 の超過リターン、Q5）")
    for per in ["学習", "検証"]:
        f = _frame(ev[(ev["period"] == per) & (ev["q"] == "Q5")], MAIN_N)["ret"].sort_values(ascending=False)
        if len(f) > 10:
            print(f"- {per}: 平均 {f.mean()*100:+.2f}% / 上位5件を除く {f.iloc[5:].mean()*100:+.2f}% / "
                  f"上下5%を除く {f.iloc[int(len(f)*.05):len(f)-int(len(f)*.05)].mean()*100:+.2f}% / "
                  f"勝ち（超過>0）の割合 {(f > 0).mean()*100:.1f}%")


if __name__ == "__main__":
    main()
