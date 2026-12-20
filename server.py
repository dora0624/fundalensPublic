"""
FundaLens Web配信サーバー & バックグラウンド定期更新 & オンデマンド銘柄分析 (server.py)

機能:
- 静的ダッシュボード配信 (dist/index.html, dist/data/latest.json)
- /api/status : DB統計・API無料枠残量・最新更新履歴・米国市場営業日判定
- /api/analyze?ticker=XXXX : 全上場7,000+銘柄から未分析の任意ティッカーをその場でライブ取得＆分析
- /api/refresh : バックグラウンドでの手動データ更新トリガー
- 毎営業日の米国引け後自動更新スケジューラ（ローカル常駐運用時）
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
import urllib.parse
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

import build
import config
from feeds import DataFeeds
from finance import finalize_all_stocks
from storage import FundaLensDB

_REFRESH_LOCK = threading.Lock()
_REFRESH_STATE: Dict[str, Any] = {
    "running": False,
    "last_started": None,
    "last_finished": None,
    "last_result": None,
    "last_trade_date_done": None,
}


def trigger_background_refresh(stage: int = 1, limit: Optional[int] = None) -> bool:
    if not _REFRESH_LOCK.acquire(blocking=False):
        return False

    def worker() -> None:
        _REFRESH_STATE["running"] = True
        _REFRESH_STATE["last_started"] = datetime.now(config.JST_TZ).strftime("%Y-%m-%d %H:%M:%S JST")
        try:
            res = build.run_build(stage=stage, limit=limit, workers=4, scheduled=False)
            _REFRESH_STATE["last_result"] = res
            if res.get("trade_date"):
                _REFRESH_STATE["last_trade_date_done"] = res["trade_date"]
        except Exception as exc:
            _REFRESH_STATE["last_result"] = {"status": "failed", "error": str(exc)}
        finally:
            _REFRESH_STATE["running"] = False
            _REFRESH_STATE["last_finished"] = datetime.now(config.JST_TZ).strftime("%Y-%m-%d %H:%M:%S JST")
            _REFRESH_LOCK.release()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return True


def scheduler_loop(stage: int = 1, limit: Optional[int] = None) -> None:
    """ローカル起動中、15分ごとに米国引け後かつ当日未更新かをチェックして自動更新する。"""
    while True:
        try:
            ok, _reason = config.should_run_scheduled_update()
            target_date = config.latest_us_trading_date().strftime("%Y-%m-%d")
            if ok and _REFRESH_STATE.get("last_trade_date_done") != target_date and not _REFRESH_STATE["running"]:
                db = FundaLensDB()
                recent = db.get_recent_runs(limit=1)
                db.close()
                already_done = bool(
                    recent and recent[0].get("trade_date") == target_date and recent[0].get("status") in ("success", "partial")
                )
                if not already_done:
                    print(f"[Scheduler] 米国営業日 {target_date} の自動更新を開始します...")
                    trigger_background_refresh(stage=stage, limit=limit)
                else:
                    _REFRESH_STATE["last_trade_date_done"] = target_date
        except Exception as exc:
            print(f"[Scheduler Error] {exc}")
        time.sleep(900)  # 15分間隔


def analyze_on_demand(ticker: str) -> Dict[str, Any]:
    """指定された米国株ティッカーをライブ取得・採点して返す。"""
    t = ticker.upper().strip().replace(".", "-")
    if not t or len(t) > 10:
        raise ValueError("無効なティッカーです")

    db = FundaLensDB()
    try:
        feeds = DataFeeds(db)
        tinfo = db.get_ticker_info(t)
        if not tinfo:
            # ユニバース未登録でも直接試行
            tinfo = {
                "ticker": t,
                "name": t,
                "exchange": "US",
                "cik": "",
                "is_sp500": 0,
                "is_ndx100": 0,
                "sector_en": None,
                "industry_en": None,
            }
        macro = db.get_latest_macro() or feeds.fetch_macro_indicators()
        spy_cache = feeds.fetch_price_history("SPY", range_str="2y", max_age_hours=24)
        spy_bars = (spy_cache or {}).get("bars") or []

        raw = build.analyze_single_raw(feeds, tinfo, spy_bars, macro, force_refresh=False)
        if not raw:
            raise LookupError(f"ティッカー {t} の株価データを取得できませんでした（上場廃止またはティッカー誤りの可能性）")

        trade_date = config.latest_us_trading_date().strftime("%Y-%m-%d")
        hist = db.get_historical_comparison(trade_date)
        finalized = finalize_all_stocks([raw], hist)[0]
        db.save_daily_snapshots(trade_date, [finalized])
        return finalized
    finally:
        db.close()


class FundaLensHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        print(f"[HTTP] {self.address_string()} - {format % args}")

    def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str) -> None:
        if not path.exists():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        body = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            self._send_file(config.DOCS_DIR / "index.html", "text/html; charset=utf-8")
            return
        if path in ("/data.json", "/data/latest.json"):
            self._send_file(config.DOCS_DIR / "data.json", "application/json; charset=utf-8")
            return
        if path == "/api/status":
            db = FundaLensDB()
            try:
                ok_sched, sched_msg = config.should_run_scheduled_update()
                self._send_json(
                    {
                        "app": "FundaLens",
                        "server_time_jst": datetime.now(config.JST_TZ).strftime("%Y-%m-%d %H:%M:%S JST"),
                        "schedule_check": {"should_run": ok_sched, "detail": sched_msg},
                        "refresh_state": _REFRESH_STATE,
                        "universe_stats": db.get_universe_stats(),
                        "api_quota_today": db.get_today_quota_summary(),
                        "recent_runs": db.get_recent_runs(limit=5),
                    }
                )
            finally:
                db.close()
            return
        if path == "/api/analyze":
            qs = urllib.parse.parse_qs(parsed.query)
            ticker = (qs.get("ticker") or [""])[0]
            try:
                stock = analyze_on_demand(ticker)
                self._send_json({"ok": True, "stock": stock})
            except LookupError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/refresh":
            qs = urllib.parse.parse_qs(parsed.query)
            stage = int((qs.get("stage") or ["1"])[0])
            limit_raw = (qs.get("limit") or [None])[0]
            limit = int(limit_raw) if limit_raw else None
            started = trigger_background_refresh(stage=stage, limit=limit)
            self._send_json(
                {
                    "ok": started,
                    "message": "バックグラウンド更新を開始しました" if started else "現在すでに更新を実行中です",
                },
                status=HTTPStatus.ACCEPTED if started else HTTPStatus.CONFLICT,
            )
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")


def main() -> None:
    parser = argparse.ArgumentParser(description="FundaLens ローカル配信＆自動更新サーバー")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("FUNDALENS_PORT", "8080")))
    parser.add_argument("--stage", type=int, default=1)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--no-scheduler", action="store_true", help="定期自動更新スレッドを無効化")
    args = parser.parse_args()

    if not args.no_scheduler:
        t = threading.Thread(target=scheduler_loop, args=(args.stage, args.limit), daemon=True)
        t.start()

    httpd = ThreadingHTTPServer((args.host, args.port), FundaLensHandler)
    print(f"FundaLens サーバー起動: http://{args.host}:{args.port}")
    print("終了するには Ctrl+C を押してください。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nサーバーを停止しました。")
        httpd.server_close()


if __name__ == "__main__":
    main()
