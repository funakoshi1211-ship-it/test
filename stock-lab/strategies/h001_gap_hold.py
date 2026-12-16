"""H-001: 決算後の窓の安値を守った銘柄だけ買う（仮説カード: research/hypotheses.md）。

買う条件（カード通り。パラメータは変えない）:
- 決算発表（決算短信 = doc_type に "FinancialStatements" を含むもの。業績予想の修正・配当予想の修正の単独開示は対象外）
- 反応日に、始値 >= 前日終値 x 1.05（窓 = GAP）
- 反応日の翌日から CONFIRM(=3) 営業日、安値が一度も反応日の安値を下回らない（安値 >= 反応日の安値）
- シグナル日 = 確認3日目（その日の終値で判定）。買うのは翌営業日の寄り付き（エンジンの仕様）

反応日:
- 引け後の発表（disc_time >= 大引け時刻）: disc_date より後の、その銘柄の最初の足
- 寄り前の発表（disc_time < 09:00）や非営業日の発表: disc_date 以降の、その銘柄の最初の足
- 取引時間中の発表（09:00 <= disc_time < 大引け）: disc_date 当日。窓（前日終値→当日始値）に決算の情報は
  入っていないため、主結果からは外し、別集計（intraday_signals）にする
- 大引け時刻は 2024-11-05 から 15:30、それより前は 15:00（東証の取引時間延長）。

対象銘柄（反応日の前営業日 = 窓の基準になる日 の情報だけを使う）:
- 時価総額 300億〜3,000億円: mktcap（百万円）が 30,000〜300,000
- 20日平均売買代金 1億円以上: 前営業日までの20日平均 turnover >= 1e8（20日分のデータがない銘柄は除外）

売り方: 損切り-8% / +10%で半分利確 / 残りは+20%か5日線割れ / 最長60営業日（往復コスト0.2%）
"""
from __future__ import annotations

import os

import numpy as np
import pandas as pd

from lab.backtest import Rules

RULES = Rules(stop_pct=0.08, take_profit_pct=0.20, partial_tp_pct=0.10, trail_ma=5,
              max_hold_days=60, cost_pct=0.002)

GAP = 0.05          # 窓の大きさ
CONFIRM = 3         # 確認日数
MKTCAP_MIN, MKTCAP_MAX = 30_000, 300_000   # 百万円
TURNOVER_MIN = 1e8  # 円
TURNOVER_DAYS = 20
SESSION_EXTENSION = pd.Timestamp("2024-11-05")  # この日から大引けが 15:30

EARNINGS_CSV = os.environ.get(
    "EARNINGS_CSV",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "events", "earnings.csv"))

# 感度確認用: True にすると、取引時間延長前も 15:30 を大引けとみなす（依頼の文字どおりの定義）
LITERAL_1530 = os.environ.get("H001_LITERAL_1530") == "1"

_CACHE: dict = {}


def _close_time(disc_date: pd.Timestamp) -> str:
    if LITERAL_1530:
        return "15:30:00"
    return "15:30:00" if disc_date >= SESSION_EXTENSION else "15:00:00"


def load_events(path: str = EARNINGS_CSV) -> pd.DataFrame:
    ev = pd.read_csv(path, dtype={"code": str, "disc_time": str})
    ev = ev[ev["doc_type"].str.contains("FinancialStatements", na=False)].copy()
    ev["disc_date"] = pd.to_datetime(ev["disc_date"])
    ev["disc_time"] = ev["disc_time"].fillna("")
    return ev[["code", "disc_date", "disc_time", "doc_type"]]


def universe_mask(df: pd.DataFrame) -> pd.Series:
    """その日の終値時点で対象銘柄の条件を満たすか（その日を含む直近20日の平均売買代金、その日の時価総額）。"""
    if "mktcap" not in df or "turnover" not in df:
        return pd.Series(False, index=df.index)
    avg_to = df["turnover"].rolling(TURNOVER_DAYS, min_periods=TURNOVER_DAYS).mean()
    return (df["mktcap"].between(MKTCAP_MIN, MKTCAP_MAX) & (avg_to >= TURNOVER_MIN)).fillna(False)


def universe(prices: dict[str, pd.DataFrame]) -> dict[str, pd.Series]:
    """ランダム比較用: シグナル日に対象銘柄の条件を満たすか。"""
    return {code: universe_mask(df) for code, df in prices.items()}


def gap_events(prices: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """対象銘柄で窓を開けた決算イベントの一覧（確認期間の結果つき）。"""
    key = (id(prices), LITERAL_1530)
    if key in _CACHE:
        return _CACHE[key]
    calendar = pd.DatetimeIndex(sorted(set().union(*[df.index for df in prices.values()])))
    cal_set = set(calendar)
    ev = load_events()
    rows = []
    stats = {"決算短信": len(ev), "価格データなし": 0, "反応日なし": 0, "前日なし": 0,
             "対象外(時価総額・売買代金)": 0, "窓なし": 0, "確認期間のデータ不足": 0, "同じ反応日の重複": 0}
    seen = set()
    for code, disc_date, disc_time in ev[["code", "disc_date", "disc_time"]].itertuples(index=False):
        df = prices.get(code)
        if df is None:
            stats["価格データなし"] += 1
            continue
        idx = df.index
        if disc_date not in cal_set:
            timing = "非営業日"
            pos = idx.searchsorted(disc_date, side="left")
        elif disc_time and disc_time < "09:00:00":
            timing = "寄り前"
            pos = idx.searchsorted(disc_date, side="left")
        elif disc_time and disc_time >= _close_time(disc_date):
            timing = "引け後"
            pos = idx.searchsorted(disc_date, side="right")
        else:
            timing = "取引時間中"
            pos = idx.searchsorted(disc_date, side="left")
            if pos < len(idx) and idx[pos] != disc_date:
                timing = "取引時間中(当日売買なし)"
        if pos >= len(idx):
            stats["反応日なし"] += 1
            continue
        if pos == 0:
            stats["前日なし"] += 1
            continue
        if (code, pos) in seen:
            stats["同じ反応日の重複"] += 1
            continue
        seen.add((code, pos))
        prev = df.iloc[pos - 1]
        avg_to = df["turnover"].iloc[max(0, pos - TURNOVER_DAYS):pos]
        ok = (len(avg_to) == TURNOVER_DAYS and avg_to.mean() >= TURNOVER_MIN
              and np.isfinite(prev["mktcap"]) and MKTCAP_MIN <= prev["mktcap"] <= MKTCAP_MAX)
        if not ok:
            stats["対象外(時価総額・売買代金)"] += 1
            continue
        g = df.iloc[pos]
        gap = g["open"] / prev["close"] - 1
        if not gap >= GAP:
            stats["窓なし"] += 1
            continue
        if pos + CONFIRM >= len(idx):
            stats["確認期間のデータ不足"] += 1
            continue
        conf = df.iloc[pos + 1: pos + 1 + CONFIRM]
        broke = conf["low"].to_numpy() < g["low"]
        held = not broke.any()
        break_date = conf.index[int(np.argmax(broke))] if not held else pd.NaT
        # 反応日・確認期間がその銘柄の連続した営業日か（売買停止などで足が飛んでいないか）
        cpos = calendar.searchsorted(idx[pos - 1])
        expected = calendar[cpos: cpos + CONFIRM + 2]
        contiguous = len(expected) == CONFIRM + 2 and (expected == idx[pos - 1: pos + CONFIRM + 1]).all()
        rows.append({
            "code": code, "disc_date": disc_date, "timing": timing, "gap_date": idx[pos],
            "universe_date": idx[pos - 1],
            "gap": gap, "held": held, "break_date": break_date,
            "signal_date": idx[pos + CONFIRM], "contiguous": contiguous,
        })
    out = pd.DataFrame(rows)
    out.attrs["stats"] = stats
    _CACHE[key] = out
    return out


MAIN_TIMINGS = ("引け後", "寄り前", "非営業日")


def _sig(df: pd.DataFrame, col: str = "signal_date") -> pd.DataFrame:
    """universe_date = 対象銘柄の判定日（反応日の前営業日）。同じ日のランダムも、この日で対象銘柄を判定する。"""
    out = df[["code", col, "universe_date"]].rename(columns={col: "date"})
    return out.drop_duplicates(["code", "date"]).reset_index(drop=True)


def signals(prices: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """主結果: 引け後・寄り前（・非営業日）の発表で、窓の安値を3日間守った銘柄。"""
    e = gap_events(prices)
    return _sig(e[e["timing"].isin(MAIN_TIMINGS) & e["held"]])


def comparison_same_timing(prices):
    """比較対象（成功基準用）: 同じ条件で窓を開けたが確認期間中に窓の日の安値を割った銘柄を、
    確認期間の終了日（=主シグナルと同じタイミング）の翌寄りで買う。"""
    e = gap_events(prices)
    return _sig(e[e["timing"].isin(MAIN_TIMINGS) & ~e["held"]])


def comparison_break_next(prices):
    """比較対象（参考）: 割った日の翌寄りで買う。"""
    e = gap_events(prices)
    return _sig(e[e["timing"].isin(MAIN_TIMINGS) & ~e["held"]], "break_date")


def all_gaps(prices):
    """参考: 確認なしで、窓を開けた銘柄すべてを確認期間終了の翌寄りで買う（= 主 + 比較対象）。"""
    e = gap_events(prices)
    return _sig(e[e["timing"].isin(MAIN_TIMINGS)])


def intraday_signals(prices):
    """別集計: 取引時間中の発表で、窓（前日終値→当日始値）+5%以上かつ安値を守った銘柄。"""
    e = gap_events(prices)
    return _sig(e[e["timing"].str.startswith("取引時間中") & e["held"]])


COMPARISONS = {
    "比較: 安値割れ(同じタイミング)": comparison_same_timing,
    "参考: 安値割れ(割った日の翌寄り)": comparison_break_next,
    "参考: 窓すべて(確認なし)": all_gaps,
    "別集計: 取引時間中の発表": intraday_signals,
}
