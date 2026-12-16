import datetime as dt
import os
import sys
import tempfile
import unittest

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lab import jquants  # noqa: E402
from lab.backtest import load_prices  # noqa: E402


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)

    def json(self):
        return self._body


class FakeSession:
    """呼び出しごとに用意した応答を順番に返す。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        return self.responses.pop(0)


def bar(date, code, o, c, **kw):
    hi, lo = (max(o, c), min(o, c)) if o is not None else (None, None)
    row = {"Date": date, "Code": code, "O": o, "H": hi, "L": lo, "C": c, "Vo": 100.0, "Va": 1e6,
           "AdjO": o, "AdjH": hi, "AdjL": lo, "AdjC": c, "AdjVo": 100.0, "MktCap": 50000.0}
    row.update(kw)
    return row


class ClientTest(unittest.TestCase):
    def client(self, responses):
        sleeps = []
        c = jquants.Client(api_key="dummy", session=FakeSession(responses), sleep=sleeps.append, retry_wait=120)
        return c, sleeps

    def test_follows_pagination_key(self):
        c, _ = self.client([FakeResponse(200, {"data": [{"a": 1}], "pagination_key": "k1"}),
                            FakeResponse(200, {"data": [{"a": 2}]})])
        rows = c.get_all("/equities/bars/daily", {"date": "2026-09-01"})
        self.assertEqual(rows, [{"a": 1}, {"a": 2}])
        self.assertEqual(c.session.calls[1][1], {"date": "2026-09-01", "pagination_key": "k1"})
        self.assertEqual(c.session.headers["x-api-key"], "dummy")

    def test_retries_after_429(self):
        c, sleeps = self.client([FakeResponse(429, {}), FakeResponse(200, {"data": [{"a": 1}]})])
        self.assertEqual(c.get_all("/x", {}), [{"a": 1}])
        self.assertIn(120, sleeps)

    def test_raises_on_auth_error(self):
        c, _ = self.client([FakeResponse(403, {"message": "invalid"})])
        with self.assertRaises(jquants.ApiError) as cm:
            c.get_all("/x", {})
        self.assertEqual(cm.exception.status, 403)

    def test_rate_limiter_spaces_calls(self):
        t = [0.0]
        slept = []
        lim = jquants.RateLimiter(5, clock=lambda: t[0], sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
        lim.wait()
        t[0] += 3
        lim.wait()
        self.assertAlmostEqual(slept[0], 9.0)  # 5回/分 = 12秒間隔


class DownloadBuildTest(unittest.TestCase):
    def test_download_resumes_and_build_writes_csv(self):
        responses = [
            FakeResponse(200, {"data": [bar("2026-09-01", "19390", 100, 102), bar("2026-09-01", "186A0", 50, 49)]}),
            FakeResponse(200, {"data": [bar("2026-09-02", "19390", 102, 105),
                                        bar("2026-09-02", "186A0", None, None, AdjO=None, AdjH=None,
                                            AdjL=None, AdjC=None)]}),
        ]
        with tempfile.TemporaryDirectory() as root:
            c = jquants.Client(api_key="dummy", session=FakeSession(responses), sleep=lambda s: None)
            r1 = jquants.download("bars", "2026-09-01", "2026-09-02", c, root=root)
            self.assertEqual(r1["取得"], 2)
            # 2回目は保存済みなので問い合わせない
            c2 = jquants.Client(api_key="dummy", session=FakeSession([]), sleep=lambda s: None)
            r2 = jquants.download("bars", "2026-09-01", "2026-09-02", c2, root=root)
            self.assertEqual(r2["保存済みで省略"], 2)
            self.assertEqual(jquants.build_prices(root), 2)
            prices = load_prices(os.path.join(root, "prices"))
            self.assertEqual(sorted(prices), ["186A", "1939"])
            self.assertEqual(len(prices["1939"]), 2)
            self.assertEqual(len(prices["186A"]), 1)  # 売買のなかった日は除く
            self.assertIn("turnover", prices["1939"].columns)

    def test_build_earnings(self):
        rows = [{"Code": "19390", "DiscDate": "2026-10-30", "DiscTime": "15:30:00", "DocType": "2QFinancialStatements",
                 "CurPerType": "2Q", "OdP": "3680000000", "FOdP": "11500000000"}]
        with tempfile.TemporaryDirectory() as root:
            c = jquants.Client(api_key="dummy", session=FakeSession([FakeResponse(200, {"data": rows})]),
                               sleep=lambda s: None)
            jquants.download("summary", "2026-10-30", "2026-10-30", c, root=root)
            self.assertEqual(jquants.build_earnings(root), 1)
            e = pd.read_csv(os.path.join(root, "events", "earnings.csv"), dtype=str)
            self.assertEqual(e.loc[0, "code"], "1939")
            self.assertEqual(e.loc[0, "f_odp"], "11500000000")


class HelpersTest(unittest.TestCase):
    def test_to_code4(self):
        self.assertEqual(jquants.to_code4("19390"), "1939")
        self.assertEqual(jquants.to_code4("186A0"), "186A")
        self.assertEqual(jquants.to_code4("25935"), "25935")  # 優先株など末尾0でないものはそのまま

    def test_free_plan_window(self):
        start, end = jquants.free_plan_window(dt.date(2026, 12, 16))
        self.assertEqual(end, "2026-09-23")
        self.assertLess(start, "2024-10-01")


if __name__ == "__main__":
    unittest.main()
