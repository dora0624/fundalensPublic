"""
FundaLens コアロジック自動検証テスト (tests/test_core.py)
- 米国夏時間(EDT) / 冬時間(EST) / NYSE休場日 / 16:15 ET以降判定
- 欠損データ過大評価防止キャップ＆仮置き禁止（WACC=None）
- 下向き50日線割れの「購入タイミング警戒」強制付与
- Altman Z-Score / Piotroski F-Score の欠損時「算出不可」厳格判定
- 重複実行防止 (has_completed_run)
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import finance
from storage import FundaLensDB


class TestFundaLensCore(unittest.TestCase):
    def test_us_schedule_dst_holidays_and_1615(self) -> None:
        # 2026-07-04(土) -> 7/3(金)が独立記念日振替休場
        self.assertFalse(config.is_us_trading_day(date(2026, 7, 3)))
        # 夏時間 EDT (UTC-4): 16:15 EDT = 20:15 UTC
        ok_at, msg = config.should_run_scheduled_update(datetime(2026, 7, 6, 20, 15, tzinfo=timezone.utc))
        self.assertTrue(ok_at, msg)
        self.assertIn("夏時間", msg)
        # 16:14 EDT = 20:14 UTC はスキップ
        ok_before, _ = config.should_run_scheduled_update(datetime(2026, 7, 6, 20, 14, tzinfo=timezone.utc))
        self.assertFalse(ok_before)
        # 冬時間 EST (UTC-5): 16:15 EST = 21:15 UTC
        ok_win, msg_win = config.should_run_scheduled_update(datetime(2026, 12, 18, 21, 15, tzinfo=timezone.utc))
        self.assertTrue(ok_win, msg_win)
        self.assertIn("冬時間", msg_win)
        # 16:10 EST = 21:10 UTC はスキップ
        ok_win_before, _ = config.should_run_scheduled_update(datetime(2026, 12, 18, 21, 10, tzinfo=timezone.utc))
        self.assertFalse(ok_win_before)

    def test_sec_rate_limit_ge_015(self) -> None:
        self.assertGreaterEqual(config.API_QUOTA_LIMITS["sec"]["min_interval_sec"], 0.15)
        self.assertEqual(config.CACHE_TTL_DAYS["sec_facts"], 7)

    def test_timing_warning_below_falling_sma50(self) -> None:
        bars = []
        for i in range(70):
            p = 150.0 - i * 0.8
            bars.append({"date": f"2026-01-{i+1:02d}", "open": p, "high": p + 1, "low": p - 1, "close": p, "volume": 1000000})
        spy_bars = [{"date": b["date"], "close": 500.0 + idx * 0.2, "high": 501.0, "low": 499.0, "volume": 1000000} for idx, b in enumerate(bars)]
        res = finance.score_technicals({"bars": bars, "meta": {}}, spy_bars)
        self.assertTrue(res["timing_warning"])
        self.assertIn("購入タイミング警戒", res["timing_status"])

    def test_missing_data_no_fake_defaults_and_risk_uncomputable(self) -> None:
        # ほとんど欠損していて売上成長だけ極端に良い銘柄
        base = finance.compute_financial_metrics(
            ticker_info={"ticker": "TEST", "name": "Test Corp", "exchange": "NASDAQ", "is_sp500": 0, "is_ndx100": 0},
            sec_cache=None,
            yahoo_cache={"summary": {"revenue_growth_yf": 0.90}, "fetched_at": "2026-12-20T00:00:00Z"},
            price_cache=None,
            macro={},  # マクロ欠損時に仮置きしないことを検証
        )
        self.assertIsNone(base["metrics"]["risk_free_rate"])
        self.assertIsNone(base["metrics"]["wacc"])

        funda = finance.score_fundamentals(base, {})
        self.assertLess(funda["coverage_pct"], 50.0)
        self.assertEqual(funda["confidence"], "低（データ不足）")
        self.assertLessEqual(funda["score"], 52.0)

        # Altman Z / Piotroski F / Beneish M は欠損項目があれば無理に算出せず None & 算出不可
        risk = finance.compute_risks(base)
        self.assertIsNone(risk["altman_z"])
        self.assertIn("算出不可", risk["altman_zone"])
        self.assertIsNone(risk["piotroski_f"])
        self.assertIn("算出不可", risk["piotroski_status"])
        self.assertIsNone(risk["beneish_m"])
        self.assertIn("算出不可", risk["beneish_status"])

    def test_duplicate_run_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = FundaLensDB(Path(td) / "test.db")
            try:
                self.assertFalse(db.has_completed_run("2026-12-18"))
                rid = db.start_pipeline_run("2026-12-18")
                db.finish_pipeline_run(rid, "success", 7500, 20, 0, 0, {})
                self.assertTrue(db.has_completed_run("2026-12-18"))
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
