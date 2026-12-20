"""
FundaLens データ更新・履歴保存・ランキング生成・HTMLビルドパイプライン (build.py)

使い方:
  py build.py                           # Stage 1 (環境変数 MAX_DEEP_ANALYZE があれば適用)
  MAX_DEEP_ANALYZE=20 py build.py       # 少数20銘柄で実機ビルドテスト
  py build.py --stage 1 --limit 60      # 引数指定でのテスト・分割実行
  py build.py --stage 2                 # 米国主要1,000銘柄
  py build.py --stage 3                 # SEC紐付け済み米国上場全銘柄
  py build.py --scheduled               # 米国東部時間(America/New_York) 営業日・16:15以降・重複自動スキップ

出力:
  - fundalens.db   (SQLite データベース・7日間SECキャッシュ・日次履歴)
  - docs/data.json (GitHub Pages / Webアプリ用 最新実データJSON)
  - docs/index.html (スタンドアロン対応ダッシュボードHTML)
  ※ 取得失敗時は前回の正常な docs/data.json / docs/index.html を上書きせず維持します。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import config
from feeds import DataFeeds
from finance import (
    compute_financial_metrics,
    compute_sector_summary,
    finalize_all_stocks,
    generate_20_rankings,
    score_technicals,
)
from storage import FundaLensDB, utc_now_iso


def analyze_single_raw(
    feeds: DataFeeds,
    ticker_info: Dict[str, Any],
    spy_bars: Optional[List[Dict[str, Any]]],
    macro: Dict[str, Dict[str, Any]],
    prefetched_price: Optional[Dict[str, Any]] = None,
    force_refresh: bool = False,
) -> Optional[Dict[str, Any]]:
    """単一銘柄の実データ（株価・SEC財務・Yahoo詳細）を取得して一次指標を算出する。"""
    ticker = ticker_info["ticker"]
    cik = ticker_info.get("cik") or ""

    price_cache = prefetched_price or feeds.fetch_price_history(
        ticker, range_str="2y", max_age_hours=0 if force_refresh else 16
    )
    if not price_cache or not price_cache.get("bars"):
        return None

    yahoo_cache = feeds.fetch_yahoo_summary(ticker, force_refresh=force_refresh)
    sec_cache = feeds.fetch_sec_financials(ticker, cik, force_refresh=force_refresh) if cik else None
    finnhub_earnings = feeds.fetch_finnhub_earnings_optional(ticker) if config.FINNHUB_API_KEY else None

    base = compute_financial_metrics(
        ticker_info=ticker_info,
        sec_cache=sec_cache,
        yahoo_cache=yahoo_cache,
        price_cache=price_cache,
        macro=macro,
        finnhub_earnings=finnhub_earnings,
    )
    tech = score_technicals(price_cache, spy_bars)

    feeds.db.update_universe_enrichment(
        ticker=ticker,
        sector_en=base["profile"].get("sector_en"),
        industry_en=base["profile"].get("industry_en"),
        industry_profile=base["profile"].get("industry_profile"),
        market_cap=base["profile"].get("market_cap"),
        last_price=tech["price"].get("current"),
        avg_volume=tech["price"].get("avg_volume_20d"),
    )
    return {"base": base, "tech": tech}


def _atomic_write_text(target_path: Path, content: str) -> None:
    """一時ファイルへ書き込んでから原子的置換することで途中破損を防ぐ。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, target_path)


def _round_floats_compact(obj: Any) -> Any:
    """JSON容量削減のため浮動小数点の過剰な桁数を丸める（実データ精度は維持）。"""
    if isinstance(obj, float):
        return round(obj, 4)
    if isinstance(obj, dict):
        return {k: _round_floats_compact(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_round_floats_compact(v) for v in obj]
    return obj


def render_dashboard(
    payload: Dict[str, Any],
    output_dir: Optional[Path] = None,
    inline_data: bool = False,
) -> Tuple[Path, Path]:
    """
    docs/data.json と docs/index.html を安全に原子出力する。
    デフォルトでは GitHub Pages / HTTP配信最適化のため docs/index.html は軽量(約40KB)にし、
    ./data.json を非同期読込する（--inline 指定時はローカル直開き用インライン埋め込みも可能）。
    """
    docs = Path(output_dir or config.DOCS_DIR)
    docs.mkdir(parents=True, exist_ok=True)

    compact_payload = _round_floats_compact(payload)
    json_path = docs / "data.json"
    json_text = json.dumps(compact_payload, ensure_ascii=False, separators=(",", ":"))
    _atomic_write_text(json_path, json_text)

    template_path = config.BASE_DIR / "template.html"
    html_path = docs / "index.html"
    if template_path.exists():
        tpl = template_path.read_text(encoding="utf-8")
        if inline_data:
            safe_json = json_text.replace("</", "<\\/")
            rendered = tpl.replace("/*__FUNDALENS_DATA__*/null", safe_json)
        else:
            rendered = tpl
        _atomic_write_text(html_path, rendered)
    return html_path, json_path


def run_build(
    stage: int = 1,
    limit: Optional[int] = None,
    workers: int = 4,
    force_refresh: bool = False,
    scheduled: bool = False,
    skip_universe_sync: bool = False,
    inline_data: bool = False,
) -> Dict[str, Any]:
    """完全自動更新パイプラインのメイン処理。"""
    t_start = time.monotonic()

    # 環境変数 MAX_DEEP_ANALYZE が指定されていて --limit 未指定なら適用
    effective_limit = limit if limit is not None else config.MAX_DEEP_ANALYZE

    # 1) 定期実行時の米国東部時間（営業日・16:15 ET以降）チェック
    if scheduled:
        ok, reason = config.should_run_scheduled_update()
        print(f"[Schedule Check] {reason}", flush=True)
        if not ok:
            return {"status": "skipped", "reason": reason}

    trade_date_str = config.latest_us_trading_date().strftime("%Y-%m-%d")
    now_jst = datetime.now(config.JST_TZ).strftime("%Y-%m-%d %H:%M JST")
    now_ny = datetime.now(config.NY_TZ).strftime("%Y-%m-%d %H:%M ET")

    db = FundaLensDB()

    # 2) 定期実行時の同一営業日・重複実行スキップ（夏/冬2枠cronの2回目等を自動回避）
    if scheduled and not force_refresh and db.has_completed_run(trade_date_str):
        msg = f"対象営業日 {trade_date_str} は既に正常更新済みのため重複実行をスキップしました"
        print(f"[Schedule Check] {msg}", flush=True)
        db.close()
        return {"status": "skipped_duplicate", "trade_date": trade_date_str, "reason": msg}

    feeds = DataFeeds(db)
    run_id = db.start_pipeline_run(trade_date_str)

    try:
        print(
            f"=== FundaLens 自動更新開始 | 対象営業日: {trade_date_str} ({now_jst}) ===",
            flush=True,
        )
        print(
            f"[Config] DB={config.DB_PATH} | Output={config.DOCS_DIR} | "
            f"SEC_UA_Custom={config.SEC_USER_AGENT_IS_CUSTOM} | "
            f"SEC_Wait>={config.API_QUOTA_LIMITS['sec']['min_interval_sec']}s | "
            f"SEC_Cache={config.CACHE_TTL_DAYS['sec_facts']}d | "
            f"ChunkSize={config.YFINANCE_CHUNK_SIZE} | MaxDeep={effective_limit or 'ALL'}",
            flush=True,
        )

        # [1/5] 米国市場ユニバース同期（~7,500+株式、新規上場・上場廃止・指数構成変更）
        universe_sync_info: Dict[str, Any] = {
            "total_active": 0, "new_listings": [], "delisted": [], "is_initial_sync": False
        }
        universe_sources: Dict[str, Any] = {}
        existing_stats = db.get_universe_stats()
        if not skip_universe_sync or existing_stats.get("active_equities", 0) < 500:
            print("[1/5] 米国全上場銘柄ユニバース同期中 (NasdaqTrader + SEC + S&P500 + NDX100)...", flush=True)
            records, universe_sources = feeds.fetch_market_universe()
            if len(records) >= 500:
                universe_sync_info = db.sync_universe(records, trade_date_str)
                print(
                    f"      -> 同期完了: 有効 {universe_sync_info['total_active']}件 / "
                    f"新規上場 {len(universe_sync_info['new_listings'])}件 / "
                    f"上場廃止 {len(universe_sync_info['delisted'])}件",
                    flush=True,
                )
            else:
                print("      -> 警告: ユニバース取得件数が少ないため前回DBを維持します。", flush=True)

        universe_stats = db.get_universe_stats()

        # [2/5] マクロ経済・金利指標 (FRED) & ベンチマーク (SPY)
        print("[2/5] マクロ指標 (FRED) および S&P500ベンチマーク (SPY) 取得中...", flush=True)
        macro = feeds.fetch_macro_indicators()
        spy_cache = feeds.fetch_price_history("SPY", range_str="2y", max_age_hours=0 if force_refresh else 12)
        spy_bars = (spy_cache or {}).get("bars") or []
        spy_latest = spy_bars[-1] if spy_bars else None
        spy_prev = spy_bars[-2] if len(spy_bars) >= 2 else None
        spy_day_chg = (
            round((spy_latest["close"] - spy_prev["close"]) / spy_prev["close"] * 100.0, 2)
            if (spy_latest and spy_prev and spy_prev["close"] > 0)
            else None
        )
        spy_chg_txt = f" ({spy_day_chg:+.2f}%)" if spy_day_chg is not None else ""
        print(
            f"      -> 10年債利回り: {(macro.get('DGS10') or {}).get('value')}% | "
            f"VIX: {(macro.get('VIXCLS') or {}).get('value')} | "
            f"SPY: ${spy_latest['close'] if spy_latest else '-'}{spy_chg_txt}",
            flush=True,
        )

        # [3/5] 対象銘柄選定（動的ユニバースのみ・固定リストなし）＋チャンク分割株価一括取得
        targets = db.select_target_tickers(stage=stage, limit=effective_limit)
        print(
            f"[3/5] 詳細分析対象: {len(targets)}銘柄 (Stage {stage}) | "
            f"チャンク分割({config.YFINANCE_CHUNK_SIZE}銘柄単位)で株価取得中...",
            flush=True,
        )
        price_batch = feeds.fetch_price_history_batch(
            [t["ticker"] for t in targets],
            chunk_size=config.YFINANCE_CHUNK_SIZE,
            max_age_hours=16,
            force_refresh=force_refresh,
        )
        price_ok_cnt = sum(1 for v in price_batch.values() if v and v.get("bars"))
        print(f"      -> 株価バッチ完了: {price_ok_cnt}/{len(targets)}銘柄取得成功", flush=True)

        # SEC EDGAR (0.16s+待機 & 7日キャッシュ) + Yahoo詳細の並列分析
        raw_items: List[Dict[str, Any]] = []
        failed_tickers: List[str] = []

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, 6))) as ex:
            fut_map = {
                ex.submit(
                    analyze_single_raw,
                    feeds,
                    tinfo,
                    spy_bars,
                    macro,
                    price_batch.get(tinfo["ticker"].upper()),
                    force_refresh,
                ): tinfo["ticker"]
                for tinfo in targets
            }
            done_cnt = 0
            for fut in concurrent.futures.as_completed(fut_map):
                tkr = fut_map[fut]
                done_cnt += 1
                try:
                    res = fut.result()
                    if res:
                        raw_items.append(res)
                    else:
                        failed_tickers.append(tkr)
                except Exception as exc:
                    failed_tickers.append(tkr)
                    if len(failed_tickers) <= 5:
                        print(f"      [warn] {tkr} 分析スキップ: {exc}", flush=True)
                if done_cnt % 20 == 0 or done_cnt == len(targets):
                    print(
                        f"      進捗: {done_cnt}/{len(targets)} (成功: {len(raw_items)}, 失敗: {len(failed_tickers)})",
                        flush=True,
                    )

        # 取得失敗時は前回の正常な docs/data.json を絶対に上書きせず維持する！
        if len(raw_items) == 0:
            err_msg = "有効な実データを1銘柄も取得できなかったため、前回の正常な docs/data.json を維持して終了します。"
            print(f"[ERROR] {err_msg}", flush=True)
            db.finish_pipeline_run(
                run_id=run_id,
                status="failed",
                universe_count=universe_stats.get("active_equities", 0),
                analyzed_count=0,
                new_listings_count=len(universe_sync_info.get("new_listings", [])),
                delisted_count=len(universe_sync_info.get("delisted", [])),
                sources=universe_sources,
                error_summary=err_msg,
            )
            return {
                "status": "failed_preserved_previous",
                "trade_date": trade_date_str,
                "analyzed_count": 0,
                "preserved_docs_json": (config.DOCS_DIR / "data.json").exists(),
                "error": err_msg,
            }

        # [4/5] パス2最終採点・同業他社比較・前回比較・20ランキング生成
        print("[4/5] 業種別採点・適正株価・3年/5年予測・リスク評価・20ランキング生成中...", flush=True)
        hist_comp = db.get_historical_comparison(trade_date_str)
        stocks = finalize_all_stocks(raw_items, hist_comp)
        db.save_daily_snapshots(trade_date_str, stocks)

        sector_summary = compute_sector_summary(stocks)
        prev_rank_date, prev_ranks = db.get_previous_ranking_positions(trade_date_str)
        rankings = generate_20_rankings(stocks, sector_summary, prev_ranks)
        db.save_ranking_history(trade_date_str, rankings)

        # 全上場銘柄の軽量検索インデックス
        all_active_rows = db.conn.execute(
            """
            SELECT ticker, name, exchange, sector_ja, is_sp500, is_ndx100
            FROM market_universe
            WHERE status='active' AND is_etf=0
            ORDER BY is_sp500 DESC, is_ndx100 DESC, ticker ASC
            """
        ).fetchall()
        universe_directory = [
            {
                "t": r["ticker"],
                "n": (r["name"] or "")[:48],
                "e": r["exchange"] or "",
                "s": r["sector_ja"] or "",
                "i": (1 if r["is_sp500"] else 0) | (2 if r["is_ndx100"] else 0),
            }
            for r in all_active_rows
        ]

        elapsed_sec = round(time.monotonic() - t_start, 1)
        quota_summary = db.get_today_quota_summary()

        # [5/5] ビルド出力（docs/data.json & docs/index.html 原子的出力）
        print("[5/5] ダッシュボード出力中 (docs/data.json & docs/index.html)...", flush=True)
        payload: Dict[str, Any] = {
            "meta": {
                "app_name": "FundaLens",
                "version": "2.1.0-free",
                "plan": "Aプラン（完全無料・月額0円・自動課金なし）",
                "trade_date": trade_date_str,
                "updated_at_utc": utc_now_iso(),
                "updated_at_jst": now_jst,
                "updated_at_ny": now_ny,
                "elapsed_sec": elapsed_sec,
                "stage": stage,
                "fallback_used": False,
                "prev_rank_date": prev_rank_date,
                "universe_stats": universe_stats,
                "universe_sync": {
                    "new_listings_count": len(universe_sync_info.get("new_listings", [])),
                    "new_listings_sample": universe_sync_info.get("new_listings", [])[:15],
                    "delisted_count": len(universe_sync_info.get("delisted", [])),
                    "delisted_sample": universe_sync_info.get("delisted", [])[:15],
                },
                "analyzed_count": len(stocks),
                "failed_count": len(failed_tickers),
                "data_sources": {
                    "primary_financials": "SEC EDGAR 公式 XBRL API (10-K/10-Q/20-F・0.16s+待機・7日間SQLiteキャッシュ)",
                    "market_universe": "NasdaqTrader 公式上場リスト + SEC CIKマスタ + S&P500/NASDAQ100公開リスト",
                    "macro_rates": "FRED 連邦準備銀行データ (公式CSV/API・遅延時Yahoo実測金利補完)",
                    "prices_and_estimates": "Yahoo Finance / yfinance (50〜100銘柄チャンク分割＋リトライ)",
                    "optional_free_apis": {
                        "FRED_API": bool(config.FRED_API_KEY),
                        "Finnhub": bool(config.FINNHUB_API_KEY),
                        "FMP": bool(config.FMP_API_KEY),
                        "AlphaVantage": bool(config.ALPHA_VANTAGE_API_KEY),
                    },
                },
                "api_quota_today": quota_summary,
                "market_benchmark": {
                    "ticker": "SPY",
                    "close": spy_latest["close"] if spy_latest else None,
                    "date": spy_latest["date"] if spy_latest else None,
                    "day_change_pct": spy_day_chg,
                },
                "macro": macro,
            },
            "sectors": sector_summary,
            "rankings": rankings,
            "stocks": stocks,
            "universe_directory": universe_directory,
        }

        html_path, json_path = render_dashboard(payload, inline_data=inline_data)

        status_label = "partial" if failed_tickers else "success"
        db.finish_pipeline_run(
            run_id=run_id,
            status=status_label,
            universe_count=universe_stats.get("active_equities", 0),
            analyzed_count=len(stocks),
            new_listings_count=len(universe_sync_info.get("new_listings", [])),
            delisted_count=len(universe_sync_info.get("delisted", [])),
            sources=universe_sources,
            error_summary=f"failed={len(failed_tickers)}" if failed_tickers else "",
        )

        print(f"=== 完了 ({elapsed_sec}秒) ===", flush=True)
        print(
            f"  分析成功: {len(stocks)}銘柄 / ユニバース株式総数: {universe_stats.get('active_equities', 0)}銘柄",
            flush=True,
        )
        print(f"  DB出力 : {config.DB_PATH}", flush=True)
        print(f"  JSON出力: {json_path}", flush=True)
        print(f"  HTML出力: {html_path}", flush=True)
        return {
            "status": status_label,
            "trade_date": trade_date_str,
            "analyzed_count": len(stocks),
            "universe_equities": universe_stats.get("active_equities", 0),
            "elapsed_sec": elapsed_sec,
            "db_path": str(config.DB_PATH),
            "json_path": str(json_path),
            "html_path": str(html_path),
        }
    except Exception as exc:
        # 例外発生時も既存の docs/data.json は上書きされない
        db.finish_pipeline_run(
            run_id=run_id,
            status="failed",
            universe_count=0,
            analyzed_count=0,
            new_listings_count=0,
            delisted_count=0,
            sources={},
            error_summary=str(exc),
        )
        raise
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="FundaLens 完全無料 米国株自動分析パイプライン")
    parser.add_argument("--stage", type=int, default=1, choices=[1, 2, 3], help="対象拡大ステージ (1:S&P500+NDX100+指数外, 2:主要1000, 3:全上場)")
    parser.add_argument("--limit", type=int, default=None, help="分析銘柄数の上限（未指定時は MAX_DEEP_ANALYZE 環境変数を参照）")
    parser.add_argument("--workers", type=int, default=4, help="並列取得ワーカー数 (1〜6)")
    parser.add_argument("--force", action="store_true", help="キャッシュ・重複スキップを無視して強制再取得")
    parser.add_argument("--scheduled", action="store_true", help="米国東部時間 営業日・16:15以降・重複自動スキップを有効化")
    parser.add_argument("--skip-universe", action="store_true", help="ユニバース同期をスキップ（既存DB使用）")
    parser.add_argument("--inline", action="store_true", help="docs/index.html にJSONを直接埋め込む（file://直開き用）")
    args = parser.parse_args()

    res = run_build(
        stage=args.stage,
        limit=args.limit,
        workers=args.workers,
        force_refresh=args.force,
        scheduled=args.scheduled,
        skip_universe_sync=args.skip_universe,
        inline_data=args.inline,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
    return 0 if res.get("status") != "failed_preserved_previous" else 1


if __name__ == "__main__":
    sys.exit(main())
