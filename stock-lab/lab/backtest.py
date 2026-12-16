"""日足ベースのスイングトレード・バックテストエンジン。

約定のルール（すべての仮説で共通）:
- シグナル日の終値までの情報で判断し、翌営業日の寄り付きで買う。
- 損切り: 安値が損切りラインに触れたらその価格で売る。ただし寄り付きが既にラインより下なら寄り付きで売る
  （窓を開けて下がると、損切りは設定した%で止まらない）。
- 利確: 高値が利確ラインに触れたらその価格で売る。寄り付きがラインより上なら寄り付きで売る。
- 同じ日に損切りと利確の両方に触れた場合は、損切りが先に起きたとみなす（保守的に扱う）。
- 半分利確のあとは、終値が移動平均を割った日の終値で残りを売る（設定した場合）。
- 最長保有日数に達した日の終値で売る。
- 往復コスト（手数料・スリッページ）を1回の取引ごとに差し引く。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, asdict

import numpy as np
import pandas as pd

PRICE_COLUMNS = ["open", "high", "low", "close", "volume"]
OPTIONAL_COLUMNS = ["turnover", "mktcap"]  # 売買代金（円）、時価総額（百万円）。あれば読み込む
DD_FRACTION = 0.10  # 最大DDの計算で、1回の取引に投じる資金の割合


@dataclass
class Rules:
    stop_pct: float | None = 0.08          # 損切り（買値からの下落率）
    take_profit_pct: float | None = 0.20   # 全部を利確する上昇率
    partial_tp_pct: float | None = 0.10    # 一部を利確する上昇率（None なら使わない）
    partial_frac: float = 0.5              # 一部利確で売る割合
    trail_ma: int | None = 5               # 一部利確後、終値がこの日数の移動平均を割ったら残りを売る
    max_hold_days: int = 80                # 最長保有（営業日）。4ヶ月 ≒ 80営業日
    cost_pct: float = 0.002                # 往復コスト

    def describe(self) -> str:
        return ", ".join(f"{k}={v}" for k, v in asdict(self).items())


def load_prices(directory: str) -> dict[str, pd.DataFrame]:
    """data/prices/{code}.csv（date,open,high,low,close,volume）を読み込む。"""
    prices: dict[str, pd.DataFrame] = {}
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".csv"):
            continue
        df = pd.read_csv(os.path.join(directory, name), parse_dates=["date"])
        missing = [c for c in PRICE_COLUMNS if c not in df.columns]
        if missing:
            raise ValueError(f"{name}: 列が足りません {missing}")
        df = df.sort_values("date").drop_duplicates("date").set_index("date")
        cols = PRICE_COLUMNS + [c for c in OPTIONAL_COLUMNS if c in df.columns]
        prices[name[:-4]] = df[cols].astype(float)
    return prices


def simulate_trade(df: pd.DataFrame, signal_date, rules: Rules) -> dict | None:
    """1回の取引をシミュレーションする。シグナル日の翌営業日に買えない場合は None。"""
    signal_date = pd.Timestamp(signal_date)
    pos = df.index.searchsorted(signal_date, side="right")  # シグナル日の翌営業日
    if pos >= len(df):
        return None
    o, h, l, c = (df[col].to_numpy() for col in ("open", "high", "low", "close"))
    entry_i = pos
    entry = o[entry_i]
    if not np.isfinite(entry) or entry <= 0:
        return None

    stop = entry * (1 - rules.stop_pct) if rules.stop_pct is not None else None
    tp = entry * (1 + rules.take_profit_pct) if rules.take_profit_pct is not None else None
    ptp = entry * (1 + rules.partial_tp_pct) if rules.partial_tp_pct is not None else None
    ma = pd.Series(c).rolling(rules.trail_ma).mean().to_numpy() if rules.trail_ma else None

    remaining = 1.0
    gross = 0.0
    partial_done = False
    exits: list[str] = []
    exit_i = entry_i
    mae = 0.0  # 保有中の最大含み損
    mfe = 0.0  # 保有中の最大含み益

    for i in range(entry_i, len(df)):
        exit_i = i
        mae = min(mae, l[i] / entry - 1)
        mfe = max(mfe, h[i] / entry - 1)
        # 損切り（最優先）
        if stop is not None and l[i] <= stop:
            px = o[i] if (i > entry_i and o[i] < stop) else stop
            gross += remaining * (px / entry - 1)
            exits.append("窓開け損切り" if px < stop else "損切り")
            remaining = 0.0
            break
        # 一部利確
        if ptp is not None and not partial_done and h[i] >= ptp:
            px = max(o[i], ptp) if i > entry_i else ptp
            frac = min(rules.partial_frac, remaining)
            gross += frac * (px / entry - 1)
            remaining -= frac
            partial_done = True
            exits.append("一部利確")
        # 全部利確
        if tp is not None and remaining > 0 and h[i] >= tp:
            px = max(o[i], tp) if i > entry_i else tp
            gross += remaining * (px / entry - 1)
            exits.append("利確")
            remaining = 0.0
            break
        # 一部利確後の移動平均割れ
        if partial_done and ma is not None and remaining > 0 and np.isfinite(ma[i]) and c[i] < ma[i]:
            gross += remaining * (c[i] / entry - 1)
            exits.append("移動平均割れ")
            remaining = 0.0
            break
        # 時間切れ
        if i - entry_i + 1 >= rules.max_hold_days:
            gross += remaining * (c[i] / entry - 1)
            exits.append("時間切れ")
            remaining = 0.0
            break

    still_open = remaining > 0
    if still_open:  # データの終わりまで保有：最終日の終値で評価
        gross += remaining * (c[exit_i] / entry - 1)
        exits.append("保有中（最終日で評価）")

    return {
        "signal_date": signal_date,
        "entry_date": df.index[entry_i],
        "entry_price": entry,
        "exit_date": df.index[exit_i],
        "hold_days": exit_i - entry_i + 1,
        "ret": gross - rules.cost_pct,
        "exit_reason": " → ".join(exits),
        "mae": mae,
        "mfe": mfe,
        "open": still_open,
    }


def run_backtest(signals: pd.DataFrame, prices: dict[str, pd.DataFrame], rules: Rules) -> pd.DataFrame:
    """signals（列: code, date）の全シグナルを個別にシミュレーションする。"""
    rows = []
    for code, date in signals[["code", "date"]].itertuples(index=False):
        df = prices.get(str(code))
        if df is None:
            continue
        t = simulate_trade(df, date, rules)
        if t is not None:
            t["code"] = str(code)
            rows.append(t)
    cols = ["code", "signal_date", "entry_date", "entry_price", "exit_date", "hold_days",
            "ret", "exit_reason", "mae", "mfe", "open"]
    return pd.DataFrame(rows, columns=cols)


def random_baseline(prices: dict[str, pd.DataFrame], n: int, rules: Rules,
                    start=None, end=None, seed: int = 0,
                    eligible: dict[str, pd.Series] | None = None) -> pd.DataFrame:
    """同じ売り方で、ランダムな銘柄・日付に買った場合。買い方に意味があるかの比較用。

    eligible（銘柄 → 日付ごとの True/False）を渡すと、その日に対象銘柄の条件を満たす
    （銘柄, シグナル日）の組の中から一様に選ぶ（仮説と同じ対象銘柄で比べるため）。
    """
    rng = np.random.default_rng(seed)
    if eligible is not None:
        pairs = []
        for code, mask in eligible.items():
            if code not in prices:
                continue
            idx = prices[code].index[:-1]  # 最終日のシグナルは翌日に買えない
            m = mask.reindex(idx).fillna(False).to_numpy(dtype=bool).copy()
            if start is not None:
                m &= idx >= pd.Timestamp(start)
            if end is not None:
                m &= idx < pd.Timestamp(end)
            pairs += [(code, d) for d in idx[m]]
        if not pairs:
            return run_backtest(pd.DataFrame(columns=["code", "date"]), prices, rules)
        pick = rng.integers(len(pairs), size=n)
        return run_backtest(pd.DataFrame([pairs[i] for i in pick], columns=["code", "date"]), prices, rules)
    codes = list(prices)
    rows = []
    for _ in range(n):
        code = codes[rng.integers(len(codes))]
        idx = prices[code].index
        if start is not None:
            idx = idx[idx >= pd.Timestamp(start)]
        if end is not None:
            idx = idx[idx < pd.Timestamp(end)]
        if len(idx) < 2:
            continue
        rows.append((code, idx[rng.integers(len(idx) - 1)]))
    return run_backtest(pd.DataFrame(rows, columns=["code", "date"]), prices, rules)


def metrics(trades: pd.DataFrame, n_boot: int = 2000, seed: int = 0) -> dict:
    """成績指標。主指標は期待値（1回あたり平均損益）。"""
    r = trades["ret"].to_numpy() if len(trades) else np.array([])
    n = len(r)
    if n == 0:
        return {"件数": 0}
    wins, losses = r[r > 0], r[r <= 0]
    rng = np.random.default_rng(seed)
    boot = rng.choice(r, size=(n_boot, n), replace=True).mean(axis=1)
    lo, hi = np.percentile(boot, [2.5, 97.5])
    # 決済日順に、毎回資金の DD_FRACTION を投じた場合の資金曲線の最大下落率（保有期間の重なりは無視した概算）
    eq = np.cumprod(1 + DD_FRACTION * trades.sort_values("exit_date")["ret"].to_numpy())
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    dd = float(np.min(eq / peak - 1))
    streak = longest = 0
    for x in trades.sort_values("exit_date")["ret"]:
        streak = streak + 1 if x <= 0 else 0
        longest = max(longest, streak)
    return {
        "件数": n,
        "勝率": float(len(wins) / n),
        "平均利益": float(wins.mean()) if len(wins) else None,
        "平均損失": float(losses.mean()) if len(losses) else None,
        "損益比": float(wins.mean() / -losses.mean()) if len(wins) and len(losses) and losses.mean() < 0 else float("nan"),
        "期待値": float(r.mean()),
        "期待値95%下限": float(lo),
        "期待値95%上限": float(hi),
        "PF": float(wins.sum() / -losses.sum()) if len(losses) and losses.sum() < 0 else float("inf"),
        "最大連敗": int(longest),
        "最大DD": dd,
        "平均保有日数": float(trades["hold_days"].mean()),
        "保有中": int(trades["open"].sum()),
    }


def cluster_ci(trades: pd.DataFrame, freq: str = "W", n_boot: int = 2000, seed: int = 0) -> tuple[float, float]:
    """期待値の95%信頼区間（シグナル日の週ごとにまとめて復元抽出するブートストラップ）。

    決算シグナルは同じ時期に集中し、同じ週の取引は相場全体の動きを共有する。1件ずつ独立とみなす
    通常のブートストラップより区間が広くなる（＝より正直）ことが多い。
    """
    if len(trades) == 0:
        return float("nan"), float("nan")
    key = trades["signal_date"].dt.to_period(freq)
    groups = [g.to_numpy() for _, g in trades.groupby(key)["ret"]]
    sums = np.array([g.sum() for g in groups])
    cnts = np.array([len(g) for g in groups])
    rng = np.random.default_rng(seed)
    pick = rng.integers(len(groups), size=(n_boot, len(groups)))
    boot = sums[pick].sum(axis=1) / cnts[pick].sum(axis=1)
    lo, hi = np.percentile(boot, [2.5, 97.5])
    return float(lo), float(hi)


def split(trades: pd.DataFrame, split_date) -> tuple[pd.DataFrame, pd.DataFrame]:
    """シグナル日で学習期間と検証期間に分ける。"""
    d = pd.Timestamp(split_date)
    return trades[trades["signal_date"] < d], trades[trades["signal_date"] >= d]


def same_day_random(signals: pd.DataFrame, prices: dict[str, pd.DataFrame], rules: Rules,
                    eligible: dict[str, pd.Series], per_signal: int = 30, seed: int = 0) -> pd.DataFrame:
    """同じ日のランダム: シグナル1件ごとに、同じシグナル日に買う銘柄を per_signal 件ランダムに選び、同じ売り方で売る。

    - 選ぶ元は「対象銘柄の判定日」に eligible が True の銘柄（シグナルの銘柄自身も含む。復元抽出）。
      判定日は signals の universe_date 列（なければシグナル日 = date）。シグナルと同じ日で判定するため。
    - 買うのはシグナルと同じく、シグナル日の翌営業日（その銘柄の次の足）の寄り付き。
    - 戻り値の sig_id は signals の何行目のシグナルに対応するか（差の計算で日付をそろえるため）。
    決算のように時期が集中するシグナルでは、期間全体から一様に選ぶランダムだと相場の時期の差を拾ってしまう。
    """
    rng = np.random.default_rng(seed)
    udates = signals["universe_date"] if "universe_date" in signals else signals["date"]
    udates = pd.to_datetime(udates)
    need = set(udates)
    by_date: dict[pd.Timestamp, list[str]] = {d: [] for d in need}
    for code in sorted(eligible):
        if code not in prices:
            continue
        m = eligible[code]
        hit = m.index[m.to_numpy(dtype=bool)]
        for d in hit.intersection(pd.DatetimeIndex(sorted(need))):
            by_date[d].append(code)
    rows = []
    for k, (d, ud) in enumerate(zip(pd.to_datetime(signals["date"]), udates)):
        pool = by_date.get(ud, [])
        if not pool:
            continue
        for code in rng.choice(pool, size=per_signal, replace=True):
            rows.append((str(code), d, k))
    picks = pd.DataFrame(rows, columns=["code", "date", "sig_id"])
    out = []
    for code, d, k in picks.itertuples(index=False):
        t = simulate_trade(prices[code], d, rules)
        if t is not None:
            t["code"] = code
            t["sig_id"] = k
            out.append(t)
    cols = ["code", "signal_date", "entry_date", "entry_price", "exit_date", "hold_days",
            "ret", "exit_reason", "mae", "mfe", "open", "sig_id"]
    return pd.DataFrame(out, columns=cols)


def cluster_diff_ci(a: pd.DataFrame, b: pd.DataFrame, freq: str = "W", n_boot: int = 2000,
                    seed: int = 0) -> tuple[float, float, float]:
    """期待値の差（a の平均 - b の平均）と、その95%信頼区間。

    シグナル日の週（freq）ごとにまとめ、週を復元抽出して、選ばれた週に入る a と b の取引で差を計算する
    （a と b を同じ週の組で抜き出すので、同じ日のランダムとの比較で相場の時期がそろう）。
    """
    if len(a) == 0 or len(b) == 0:
        return float("nan"), float("nan"), float("nan")
    ka, kb = a["signal_date"].dt.to_period(freq), b["signal_date"].dt.to_period(freq)
    keys = sorted(set(ka) | set(kb))
    sa = a.groupby(ka)["ret"].sum().reindex(keys, fill_value=0.0).to_numpy()
    na = a.groupby(ka)["ret"].count().reindex(keys, fill_value=0).to_numpy()
    sb = b.groupby(kb)["ret"].sum().reindex(keys, fill_value=0.0).to_numpy()
    nb = b.groupby(kb)["ret"].count().reindex(keys, fill_value=0).to_numpy()
    rng = np.random.default_rng(seed)
    pick = rng.integers(len(keys), size=(n_boot, len(keys)))
    with np.errstate(invalid="ignore", divide="ignore"):
        d = sa[pick].sum(1) / na[pick].sum(1) - sb[pick].sum(1) / nb[pick].sum(1)
    d = d[np.isfinite(d)]
    lo, hi = np.percentile(d, [2.5, 97.5])
    return float(a["ret"].mean() - b["ret"].mean()), float(lo), float(hi)
