"""見本：仮説ファイルの書き方（未検証。売買ルールとして採用していない）。

シグナル: 終値が過去20日の最高値を上抜け、かつ出来高が過去20日平均の2倍以上。
売り方: 損切り-8% / +10%で半分利確 / 残りは+20%か5日線割れ / 最長60営業日。
"""
import pandas as pd

from lab.backtest import Rules

RULES = Rules(stop_pct=0.08, take_profit_pct=0.20, partial_tp_pct=0.10, trail_ma=5, max_hold_days=60)

LOOKBACK = 20
VOLUME_MULT = 2.0


def signals(prices: dict[str, pd.DataFrame]) -> pd.DataFrame:
    rows = []
    for code, df in prices.items():
        prev_high = df["high"].rolling(LOOKBACK).max().shift(1)   # 前日までの高値（当日を含めない）
        avg_vol = df["volume"].rolling(LOOKBACK).mean().shift(1)
        hit = (df["close"] > prev_high) & (df["volume"] >= VOLUME_MULT * avg_vol)
        rows += [(code, d) for d in df.index[hit.fillna(False)]]
    return pd.DataFrame(rows, columns=["code", "date"])
