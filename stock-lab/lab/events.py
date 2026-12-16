"""決算イベントを扱う共通の部品（H-005 以降で使う）。

H-001（strategies/h001_gap_hold.py）と同じ扱い:
- 反応日: 引け後の発表（disc_time >= 大引け）は、発表日より後のその銘柄の最初の足。寄り前（09:00より前）と
  非営業日の発表は、発表日以降の最初の足。取引時間中の発表は発表日当日。
- 大引けは 2024-11-04 まで 15:00、2024-11-05 から 15:30（東証の取引時間延長）。
- 対象銘柄: 判定日の時価総額 300億〜3,000億円、判定日を含む直近20日の平均売買代金 1億円以上（20日分ないと除外）。

期間の決まり（research/hypotheses.md）: 2026-09-19 以降のデータは集計に使わない。DATA_END より後の
株価・開示は読み込み時に捨てる（将来データが増えても混ざらないように）。
"""
from __future__ import annotations

import os

import numpy as np
import pandas as pd

DATA_END = pd.Timestamp("2026-09-18")
SPLIT = pd.Timestamp("2026-01-01")
SESSION_EXTENSION = pd.Timestamp("2024-11-05")  # この日から大引けが 15:30
MKTCAP_MIN, MKTCAP_MAX = 30_000, 300_000        # 百万円
TURNOVER_MIN = 1e8                              # 円
TURNOVER_DAYS = 20
INDEX_CODE = "1321"

EARNINGS_CSV = os.environ.get(
    "EARNINGS_CSV",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "events", "earnings.csv"))


def close_time(disc_date: pd.Timestamp) -> str:
    return "15:30:00" if disc_date >= SESSION_EXTENSION else "15:00:00"


def truncate_prices(prices: dict[str, pd.DataFrame], end=DATA_END) -> dict[str, pd.DataFrame]:
    """end より後の足を捨てる。足が残らない銘柄は除く。"""
    end = pd.Timestamp(end)
    out = {}
    for code, df in prices.items():
        d = df[df.index <= end]
        if len(d):
            out[code] = d
    return out


def load_earnings(path: str = EARNINGS_CSV, end=DATA_END) -> pd.DataFrame:
    """earnings.csv を読み、end より後の開示を捨てる。並び順は disc_date, disc_time, disc_no。"""
    ev = pd.read_csv(path, dtype={"code": str, "disc_time": str, "disc_no": str, "period": str})
    ev["disc_date"] = pd.to_datetime(ev["disc_date"])
    for c in ("fy_end", "nx_fy_end"):
        if c in ev:
            ev[c] = pd.to_datetime(ev[c])
    ev["disc_time"] = ev["disc_time"].fillna("")
    ev = ev[ev["disc_date"] <= pd.Timestamp(end)]
    return ev.sort_values(["disc_date", "disc_time", "disc_no"], kind="mergesort").reset_index(drop=True)


def market_calendar(prices: dict[str, pd.DataFrame]) -> pd.DatetimeIndex:
    """営業日のカレンダー。1321 があればその取引日、なければ全銘柄の日付の和。"""
    if INDEX_CODE in prices:
        return prices[INDEX_CODE].index
    return pd.DatetimeIndex(sorted(set().union(*[df.index for df in prices.values()])))


def timing_of(disc_date: pd.Timestamp, disc_time: str, cal_set) -> str:
    if disc_date not in cal_set:
        return "非営業日"
    if disc_time and disc_time < "09:00:00":
        return "寄り前"
    if disc_time and disc_time >= close_time(disc_date):
        return "引け後"
    return "取引時間中"


def reaction_pos(idx: pd.DatetimeIndex, disc_date: pd.Timestamp, timing: str) -> int:
    """その銘柄の足の中で、反応日の位置（idx の添字）。len(idx) なら反応日がまだない。"""
    side = "right" if timing == "引け後" else "left"
    return int(idx.searchsorted(disc_date, side=side))


def universe_mask(df: pd.DataFrame) -> pd.Series:
    """その日の終値時点で対象銘柄の条件を満たすか（その日の時価総額、その日を含む直近20日の平均売買代金）。"""
    if "mktcap" not in df or "turnover" not in df:
        return pd.Series(False, index=df.index)
    avg_to = df["turnover"].rolling(TURNOVER_DAYS, min_periods=TURNOVER_DAYS).mean()
    return (df["mktcap"].between(MKTCAP_MIN, MKTCAP_MAX) & (avg_to >= TURNOVER_MIN)).fillna(False)


def universe(prices: dict[str, pd.DataFrame]) -> dict[str, pd.Series]:
    return {code: universe_mask(df) for code, df in prices.items()}


def regime(prices: dict[str, pd.DataFrame], ma: int = 25) -> pd.Series | None:
    """1321 の終値が25日移動平均より上か（"上" / "下" / "不明"）。"""
    if INDEX_CODE not in prices:
        return None
    c = prices[INDEX_CODE]["close"]
    m = c.rolling(ma).mean()
    return pd.Series(np.where(m.isna(), "不明", np.where(c > m, "上", "下")), index=c.index)
