"""J-Quants API V2 からデータを取得し、バックテスト用のCSVを作る。

仕様: https://jpx-jquants.com/llms.txt （V2・APIキーを x-api-key ヘッダーで送る方式）
- 株価は「日付ごとに全銘柄」を取得する。上場廃止になった銘柄も、その日の時点のデータに含まれるため、
  今も上場している銘柄だけを見る偏り（生存者バイアス）を避けられる。
- 取得した生データは data/raw/ に日付ごとに保存し、途中で止まっても続きから再開できる。
- 無料プランは1分あたり5回まで。超えると429が返るので、2分待って再試行する。

APIキー: 環境変数 JQUANTS_API_KEY から読む。クラウド環境でプロキシがキーを付ける場合は、
JQUANTS_API_KEY=proxy-injected のように仮の値でよい（プロキシが上書きする）。

使い方（stock-lab ディレクトリで）:
  python3 -m lab.jquants download bars --from 2024-10-01 --to 2026-09-20
  python3 -m lab.jquants download summary --from 2024-10-01 --to 2026-09-20
  python3 -m lab.jquants build
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import os
import sys
import time

import pandas as pd
import requests

BASE_URL = "https://api.jquants.com/v2"
ENDPOINTS = {
    "bars": "/equities/bars/daily",   # 株価（日足）。date を指定すると全銘柄
    "summary": "/fins/summary",       # 決算短信の要約。date は開示日（DiscDate）
}
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(HERE, "data")


class RateLimiter:
    """1分あたりの回数を守るため、前回の呼び出しから一定時間あける。"""

    def __init__(self, per_minute: float, clock=time.monotonic, sleep=time.sleep):
        self.interval = 60.0 / per_minute
        self.clock, self.sleep = clock, sleep
        self.last: float | None = None

    def wait(self) -> None:
        now = self.clock()
        if self.last is not None and now - self.last < self.interval:
            self.sleep(self.interval - (now - self.last))
        self.last = self.clock()


class Client:
    def __init__(self, api_key: str | None = None, per_minute: float = 5, session=None,
                 sleep=time.sleep, retry_wait: float = 120, max_retries: int = 3):
        key = api_key or os.environ.get("JQUANTS_API_KEY")
        if not key:
            raise SystemExit("JQUANTS_API_KEY が設定されていません（クラウド環境では proxy-injected でよい）")
        self.session = session or requests.Session()
        self.session.headers["x-api-key"] = key
        self.limiter = RateLimiter(per_minute, sleep=sleep)
        self.sleep, self.retry_wait, self.max_retries = sleep, retry_wait, max_retries

    def get_all(self, path: str, params: dict) -> list[dict]:
        """pagination_key が無くなるまで繰り返し取得し、data を連結して返す。"""
        rows: list[dict] = []
        params = dict(params)
        while True:
            body = self._get(path, params)
            rows.extend(body.get("data", []))
            key = body.get("pagination_key")
            if not key:
                return rows
            params["pagination_key"] = key

    def _get(self, path: str, params: dict) -> dict:
        for attempt in range(self.max_retries + 1):
            self.limiter.wait()
            r = self.session.get(BASE_URL + path, params=params, timeout=60)
            if r.status_code == 429 and attempt < self.max_retries:
                print(f"  429（回数制限）: {self.retry_wait:.0f}秒待って再試行", file=sys.stderr)
                self.sleep(self.retry_wait)
                continue
            if r.status_code != 200:
                raise ApiError(r.status_code, r.text[:300])
            return r.json()
        raise ApiError(429, "回数制限が解除されません")


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


def weekdays(start: str, end: str) -> list[str]:
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start, end)]


def raw_path(kind: str, date: str, root: str = DATA_DIR) -> str:
    return os.path.join(root, "raw", kind, f"{date}.json.gz")


def download(kind: str, start: str, end: str, client: Client, root: str = DATA_DIR,
             max_requests: int | None = None) -> dict:
    """平日ごとに取得して保存する。保存済みの日は飛ばす。祝日は空のデータとして保存する。"""
    done = skipped = failed = 0
    for date in weekdays(start, end):
        path = raw_path(kind, date, root)
        if os.path.exists(path):
            skipped += 1
            continue
        if max_requests is not None and done >= max_requests:
            break
        try:
            rows = client.get_all(ENDPOINTS[kind], {"date": date})
        except ApiError as e:
            print(f"{kind} {date}: 取得できません {e}", file=sys.stderr)
            failed += 1
            if e.status in (401, 403):
                raise
            continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False)
        os.replace(tmp, path)
        done += 1
        print(f"{kind} {date}: {len(rows)}件", flush=True)
    return {"取得": done, "保存済みで省略": skipped, "失敗": failed}


def to_code4(code: str) -> str:
    """J-Quants の5桁コード（末尾0）を、ふだん使う4桁（英数字を含む）に直す。優先株などはそのまま。"""
    code = str(code)
    return code[:4] if len(code) == 5 and code.endswith("0") else code


def read_raw(kind: str, root: str = DATA_DIR) -> pd.DataFrame:
    d = os.path.join(root, "raw", kind)
    frames = []
    for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if name.endswith(".json.gz"):
            with gzip.open(os.path.join(d, name), "rt", encoding="utf-8") as f:
                rows = json.load(f)
            if rows:
                frames.append(pd.DataFrame(rows))
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def build_prices(root: str = DATA_DIR) -> int:
    """生データから data/prices/{code}.csv を作る。価格は分割調整済み（Adj*）。配当は調整されない。"""
    df = read_raw("bars", root)
    if df.empty:
        return 0
    df = df.dropna(subset=["AdjO", "AdjH", "AdjL", "AdjC"])  # 売買がなかった日は除く
    out = pd.DataFrame({
        "code": df["Code"].map(to_code4),
        "date": pd.to_datetime(df["Date"]).dt.strftime("%Y-%m-%d"),
        "open": df["AdjO"], "high": df["AdjH"], "low": df["AdjL"], "close": df["AdjC"],
        "volume": df["AdjVo"],
        "turnover": df["Va"],  # 売買代金（円）
        "mktcap": df["MktCap"] if "MktCap" in df else float("nan"),  # 時価総額（百万円）。2026-12-28以降のAPIでは提供されない
    })
    prices_dir = os.path.join(root, "prices")
    os.makedirs(prices_dir, exist_ok=True)
    n = 0
    for code, g in out.groupby("code"):
        g.drop(columns="code").sort_values("date").drop_duplicates("date").to_csv(
            os.path.join(prices_dir, f"{code}.csv"), index=False)
        n += 1
    return n


EARNINGS_COLUMNS = {
    "Code": "code", "DiscDate": "disc_date", "DiscTime": "disc_time", "DocType": "doc_type",
    "CurPerType": "period", "CurFYEn": "fy_end",
    "Sales": "sales", "OP": "op", "OdP": "odp", "NP": "np",
    "FSales": "f_sales", "FOP": "f_op", "FOdP": "f_odp", "FNP": "f_np", "FDivAnn": "f_div",
    # 通期決算短信では今期の予想（F*）が空で、来期の予想は NxF* に入る。上方修正の「前回予想」を取るのに必要
    "NxtFYEn": "nx_fy_end", "NxFSales": "nx_f_sales", "NxFOP": "nx_f_op", "NxFOdP": "nx_f_odp",
    "NxFNp": "nx_f_np", "DiscNo": "disc_no",
}


def build_earnings(root: str = DATA_DIR) -> int:
    """決算短信・業績修正の開示一覧を data/events/earnings.csv に作る。

    disc_time が15:30以降（引け後）なら、株価が反応するのは翌営業日。シグナルを作るときに注意する。
    """
    df = read_raw("summary", root)
    if df.empty:
        return 0
    cols = [c for c in EARNINGS_COLUMNS if c in df.columns]
    out = df[cols].rename(columns=EARNINGS_COLUMNS)
    out["code"] = out["code"].map(to_code4)
    out = out.sort_values(["disc_date", "disc_time", "code"])
    events_dir = os.path.join(root, "events")
    os.makedirs(events_dir, exist_ok=True)
    out.to_csv(os.path.join(events_dir, "earnings.csv"), index=False)
    return len(out)


def free_plan_window(today: dt.date | None = None) -> tuple[str, str]:
    """無料プランで取れる期間（12週間前〜2年12週間前）。端は数日の余裕をみる。"""
    today = today or dt.date.today()
    end = today - dt.timedelta(weeks=12)
    start = end - dt.timedelta(days=365 * 2) + dt.timedelta(days=7)
    return start.isoformat(), end.isoformat()


def main() -> None:
    ap = argparse.ArgumentParser(description="J-Quants からデータを取得する")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("download")
    d.add_argument("kind", choices=sorted(ENDPOINTS))
    d.add_argument("--from", dest="start")
    d.add_argument("--to", dest="end")
    d.add_argument("--per-minute", type=float, default=5, help="1分あたりの回数（無料プランは5）")
    d.add_argument("--max-requests", type=int)
    sub.add_parser("build")
    sub.add_parser("window")
    args = ap.parse_args()

    if args.cmd == "window":
        print(*free_plan_window())
    elif args.cmd == "download":
        start, end = free_plan_window()
        result = download(args.kind, args.start or start, args.end or end,
                          Client(per_minute=args.per_minute), max_requests=args.max_requests)
        print(result)
    else:
        print(f"株価CSV: {build_prices()}銘柄 / 決算開示: {build_earnings()}件")


if __name__ == "__main__":
    main()
