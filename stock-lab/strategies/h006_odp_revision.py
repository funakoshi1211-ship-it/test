"""H-006: 経常利益予想の上方修正（+10%以上）を反応日の寄りで買う（仮説カード: research/hypotheses.md）。

カードの定義（変えない）:
- 対象となる開示: doc_type が EarnForecastRevision（完全一致）の開示と、doc_type に FinancialStatements を含む
  1Q〜3Q の開示。通期決算短信（period=FY）は、来期の最初の予想（nx_f_odp）を「直前の予想」としてだけ使う。
- 新しい予想 = その開示の f_odp（その行の fy_end の通期予想）。
- 直前の予想 = 同じ銘柄で、より前（disc_date, disc_time, disc_no の順）の開示のうち、同じ fy_end の経常利益予想を
  持つ最も新しいもの。決算短信・業績修正の行は f_odp（fy_end 一致）、通期決算短信の行は nx_f_odp（nx_fy_end 一致）。
  値のない行は飛ばす。
- 修正率 = 新 / 直前 - 1。直前が見つからない・直前 <= 0・新が欠損なら除外。
- 同じ銘柄で反応日が同じ開示はまとめて1件。新しい予想 = その中で最後に出た（対象となる）開示の値、直前の予想 =
  その中で最初に出た開示より前の予想。
  実装上の扱い: 「その中」には、同じ反応日の通期決算短信も含める（直前の予想が、シグナル日の大引けより後の開示から
  取られないようにするため）。新しい予想は、その中で最後に出た「対象となる開示」の f_odp（欠損なら除外）。
- 買う条件: 修正率 >= +10%。
- 反応日: lab/events.py（H-001・H-005 と同じ）。
- シグナル日 = 反応日の前の足（その銘柄）。エンジンは翌営業日（= 反応日）の寄りで買う。
- 対象銘柄: シグナル日の時価総額 300億〜3,000億円、シグナル日までの20日平均売買代金 1億円以上。
- 取引時間中（09:00〜大引け）の発表を含むまとまりは主結果から除き、参考として「発表日の翌営業日の寄り」で買う
  別集計にする（判定に使わない）。
- 売り方: H-001 と同じ。
"""
from __future__ import annotations

import os

import numpy as np
import pandas as pd

from lab.backtest import Rules
from lab.events import close_time, load_earnings, market_calendar, reaction_pos, timing_of, universe_mask
from lab.events import universe as _universe

RULES = Rules(stop_pct=0.08, take_profit_pct=0.20, partial_tp_pct=0.10, trail_ma=5,
              max_hold_days=60, cost_pct=0.002)

MIN_REVISION = 0.10
EVENTS_OUT = os.environ.get("H006_EVENTS_OUT")  # 指定するとイベント明細を CSV に保存する
# 感度確認用（判定に使わない）: まとまりの最後の対象となる開示に f_odp がないとき、値のある最後の開示を使う
NEW_FALLBACK = os.environ.get("H006_NEW_FALLBACK") == "1"

_CACHE: dict = {}


def universe(prices):
    return _universe(prices)


def _dt(d: pd.Timestamp, t: str) -> pd.Timestamp:
    return pd.Timestamp(f"{d.date()} {t or '00:00:00'}")


def revision_events(prices: dict[str, pd.DataFrame]) -> pd.DataFrame:
    key = id(prices)
    if key in _CACHE:
        return _CACHE[key]
    cal = market_calendar(prices)
    cal_set = set(cal)
    ev = load_earnings()
    is_efr = ev["doc_type"] == "EarnForecastRevision"
    is_fs = ev["doc_type"].str.contains("FinancialStatements", na=False)
    is_fy = is_fs & (ev["period"] == "FY")
    ev = ev[is_efr | is_fs].copy()
    ev["candidate"] = (is_efr | (is_fs & ev["period"].isin(["1Q", "2Q", "3Q"])))[ev.index]
    ev["is_fy"] = is_fy[ev.index]
    # その行が持つ「通期の経常利益予想」（どの fy_end の予想か）
    ev["fc_end"] = np.where(ev["is_fy"], ev["nx_fy_end"], ev["fy_end"])
    ev["fc_val"] = np.where(ev["is_fy"], ev["nx_f_odp"], np.where(ev["candidate"], ev["f_odp"], np.nan))
    ev["fc_end"] = pd.to_datetime(ev["fc_end"])

    stats = {"対象の開示(業績修正+決算短信)": int(len(ev)), "うち対象となる開示": int(ev["candidate"].sum())}
    rows = []
    for code, g in ev.groupby("code", sort=False):
        g = g.reset_index(drop=True)  # load_earnings の並び（disc_date, disc_time, disc_no）のまま
        df = prices.get(code)
        if df is None:
            stats["価格データなし(まとまり単位でなく行数)"] = stats.get("価格データなし(まとまり単位でなく行数)", 0) + \
                int(g["candidate"].sum())
            continue
        idx = df.index
        timing = [timing_of(d, t, cal_set) for d, t in zip(g["disc_date"], g["disc_time"])]
        pos = [reaction_pos(idx, d, tm) for d, tm in zip(g["disc_date"], timing)]
        g["timing"], g["pos"] = timing, pos
        umask = None
        for p, grp in g.groupby("pos", sort=True):
            if not grp["candidate"].any():
                continue
            cands = grp[grp["candidate"]]
            if NEW_FALLBACK and cands["f_odp"].notna().any():
                cands = cands[cands["f_odp"].notna()]
            first_i, last = grp.index.min(), cands.iloc[-1]
            rec = {"code": code, "n_docs": len(grp), "has_fy_in_group": bool(grp["is_fy"].any()),
                   "doc_types": "+".join(grp["doc_type"].str.replace("FinancialStatements_", "FS_")),
                   "periods": "+".join(grp["period"]),
                   "first_disc": _dt(grp["disc_date"].iloc[0], grp["disc_time"].iloc[0]),
                   "last_disc": _dt(last["disc_date"], last["disc_time"]),
                   "max_disc": max(_dt(d, t) for d, t in zip(grp["disc_date"], grp["disc_time"])),
                   "intraday_in_group": bool((grp["timing"] == "取引時間中").any()),
                   "last_timing": last["timing"], "fy_end": last["fy_end"], "new": last["f_odp"],
                   "last_doc": last["doc_type"], "last_period": last["period"]}
            rec["new_missing_but_other_has"] = bool(pd.isna(last["f_odp"]) and
                                                    grp.loc[grp["candidate"], "f_odp"].notna().any())
            # 直前の予想: まとまりの最初の開示より前で、同じ fy_end の予想を持つ最も新しい行
            before = g.loc[: first_i - 1]
            hit = before[(before["fc_end"] == last["fy_end"]) & before["fc_val"].notna()]
            if len(hit):
                h = hit.iloc[-1]
                rec.update(prior=h["fc_val"], prior_doc=h["doc_type"], prior_period=h["period"],
                           prior_disc=_dt(h["disc_date"], h["disc_time"]), prior_timing=h["timing"],
                           prior_pos=h["pos"])
            else:
                rec.update(prior=np.nan, prior_doc=None, prior_period=None, prior_disc=pd.NaT,
                           prior_timing=None, prior_pos=np.nan)
            if p >= len(idx) or p == 0:
                rec.update(status="反応日なし/前の足なし")
                rows.append(rec)
                continue
            rec.update(reaction_date=idx[p], signal_date=idx[p - 1])
            if umask is None:
                umask = universe_mask(df).to_numpy()
            rec["eligible"] = bool(umask[p - 1])
            rec["mktcap_sig"] = df["mktcap"].iloc[p - 1] if "mktcap" in df else np.nan
            if pd.isna(rec["new"]):
                rec["status"] = "新しい予想が欠損"
            elif pd.isna(rec["prior"]):
                rec["status"] = "直前の予想なし"
            elif rec["prior"] <= 0:
                rec["status"] = "直前の予想<=0"
            else:
                rec["status"] = "修正率あり"
                rec["rev"] = rec["new"] / rec["prior"] - 1
            # 反応日の寄りの窓と、寄りが張り付き（始値=高値=安値=終値）か（買えない可能性の目安）
            o, c_prev = df["open"].iloc[p], df["close"].iloc[p - 1]
            rec["open_gap"] = o / c_prev - 1
            rec["flat_bar"] = bool(df["open"].iloc[p] == df["high"].iloc[p] == df["low"].iloc[p] == df["close"].iloc[p])
            if p + 1 < len(idx):
                rec["next_date"] = idx[p + 1]
            rows.append(rec)
    out = pd.DataFrame(rows)
    out["rev"] = out.get("rev", np.nan)
    out["main"] = (out["status"] == "修正率あり") & out["eligible"].fillna(False).astype(bool) & \
        (out["rev"] >= MIN_REVISION) & ~out["intraday_in_group"]
    out["intraday_ref"] = (out["status"] == "修正率あり") & out["eligible"].fillna(False).astype(bool) & \
        (out["rev"] >= MIN_REVISION) & out["intraday_in_group"]
    out.attrs["stats"] = stats
    if EVENTS_OUT:
        out.to_csv(EVENTS_OUT, index=False)
    _CACHE[key] = out
    return out


def signals(prices):
    """主結果: 引け後・寄り前・非営業日の開示で、経常利益予想の修正率 >= +10%。シグナル日 = 反応日の前の足。"""
    e = revision_events(prices)
    s = e[e["main"]][["code", "signal_date"]].rename(columns={"signal_date": "date"})
    s["universe_date"] = s["date"]
    return s.drop_duplicates(["code", "date"]).reset_index(drop=True)


def intraday_signals(prices):
    """参考（判定に使わない）: 取引時間中の発表を含むまとまり。発表日（= 反応日）の翌営業日の寄りで買う。
    対象銘柄の判定は主結果と同じく反応日の前の足。"""
    e = revision_events(prices)
    s = e[e["intraday_ref"]][["code", "reaction_date", "signal_date"]].rename(
        columns={"reaction_date": "date", "signal_date": "universe_date"})
    return s.drop_duplicates(["code", "date"]).reset_index(drop=True)


COMPARISONS = {"参考: 取引時間中の発表（発表日の翌営業日の寄りで買う）": intraday_signals}
