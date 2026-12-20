"""
FundaLens SQLite データベース＆キャッシュ・履歴管理モジュール

機能:
- 米国全上場ユニバース管理（新規上場・上場廃止の自動検知）
- SEC EDGAR / Yahoo Finance / FRED の差分取得キャッシュ
- 毎営業日の分析スナップショット保存（前日・前週・前月比較）
- 20種類ランキングの営業日別順位履歴（前回順位・順位変動・新規ランクイン）
- 無料API日次クォータカウンター（超過による自動課金・ブロック防止）
- 障害時の前回正常データ保持（ロールバック安全設計）
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import config


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FundaLensDB:
    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path or config.DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.init_schema()

    def close(self) -> None:
        self.conn.close()

    def init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS market_universe (
                ticker TEXT PRIMARY KEY,
                name TEXT,
                exchange TEXT,
                cik TEXT,
                is_etf INTEGER DEFAULT 0,
                is_sp500 INTEGER DEFAULT 0,
                is_ndx100 INTEGER DEFAULT 0,
                is_r2000 INTEGER DEFAULT 0,
                sector_en TEXT,
                sector_ja TEXT,
                industry_en TEXT,
                industry_profile TEXT,
                market_cap REAL,
                last_price REAL,
                avg_volume REAL,
                status TEXT DEFAULT 'active', -- active / delisted
                first_seen_date TEXT,
                last_seen_date TEXT,
                delisted_date TEXT,
                updated_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_universe_status ON market_universe(status);
            CREATE INDEX IF NOT EXISTS idx_universe_indices ON market_universe(is_sp500, is_ndx100);

            CREATE TABLE IF NOT EXISTS sec_facts_cache (
                ticker TEXT PRIMARY KEY,
                cik TEXT,
                sic TEXT,
                sic_desc TEXT,
                latest_filing_date TEXT,
                latest_form TEXT,
                parsed_json TEXT,
                fetched_at TEXT
            );

            CREATE TABLE IF NOT EXISTS yahoo_summary_cache (
                ticker TEXT PRIMARY KEY,
                summary_json TEXT,
                fetched_at TEXT
            );

            CREATE TABLE IF NOT EXISTS price_cache (
                ticker TEXT PRIMARY KEY,
                last_bar_date TEXT,
                bars_json TEXT,
                meta_json TEXT,
                fetched_at TEXT
            );

            CREATE TABLE IF NOT EXISTS macro_indicators (
                series_id TEXT NOT NULL,
                obs_date TEXT NOT NULL,
                value REAL,
                source TEXT,
                fetched_at TEXT,
                PRIMARY KEY (series_id, obs_date)
            );

            CREATE TABLE IF NOT EXISTS daily_snapshots (
                trade_date TEXT NOT NULL,
                ticker TEXT NOT NULL,
                total_score REAL,
                funda_score REAL,
                tech_score REAL,
                tenbagger_score REAL,
                rank_grade TEXT,
                data_coverage REAL,
                confidence TEXT,
                price REAL,
                market_cap REAL,
                risk_level INTEGER,
                sector_ja TEXT,
                industry_profile TEXT,
                is_new_discovery INTEGER DEFAULT 0,
                payload_json TEXT,
                created_at TEXT,
                PRIMARY KEY (trade_date, ticker)
            );

            CREATE INDEX IF NOT EXISTS idx_snapshots_ticker ON daily_snapshots(ticker, trade_date);
            CREATE INDEX IF NOT EXISTS idx_snapshots_date ON daily_snapshots(trade_date);

            CREATE TABLE IF NOT EXISTS ranking_history (
                trade_date TEXT NOT NULL,
                ranking_id TEXT NOT NULL,
                ticker TEXT NOT NULL,
                rank_pos INTEGER NOT NULL,
                metric_value REAL,
                score REAL,
                PRIMARY KEY (trade_date, ranking_id, ticker)
            );

            CREATE INDEX IF NOT EXISTS idx_rank_lookup ON ranking_history(ranking_id, trade_date, rank_pos);

            CREATE TABLE IF NOT EXISTS api_usage_log (
                usage_date TEXT NOT NULL,
                provider TEXT NOT NULL,
                request_count INTEGER DEFAULT 0,
                error_count INTEGER DEFAULT 0,
                updated_at TEXT,
                PRIMARY KEY (usage_date, provider)
            );

            CREATE TABLE IF NOT EXISTS pipeline_runs (
                run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date TEXT,
                started_at TEXT,
                finished_at TEXT,
                status TEXT, -- running / success / partial / failed
                universe_count INTEGER,
                analyzed_count INTEGER,
                new_listings_count INTEGER,
                delisted_count INTEGER,
                sources_json TEXT,
                error_summary TEXT
            );
            """
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    # APIクォータ管理（無料枠ハード上限）
    # ------------------------------------------------------------------
    def get_api_usage_today(self, provider: str) -> int:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            row = self.conn.execute(
                "SELECT request_count FROM api_usage_log WHERE usage_date=? AND provider=?",
                (today, provider),
            ).fetchone()
        return int(row["request_count"]) if row else 0

    def can_call_api(self, provider: str) -> bool:
        cap = int(config.API_QUOTA_LIMITS.get(provider, {}).get("daily_hard_cap", 1000))
        return self.get_api_usage_today(provider) < cap

    def record_api_call(self, provider: str, is_error: bool = False) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        now = utc_now_iso()
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO api_usage_log(usage_date, provider, request_count, error_count, updated_at)
                VALUES(?, ?, 1, ?, ?)
                ON CONFLICT(usage_date, provider) DO UPDATE SET
                    request_count = request_count + 1,
                    error_count = error_count + excluded.error_count,
                    updated_at = excluded.updated_at
                """,
                (today, provider, 1 if is_error else 0, now),
            )
            self.conn.commit()

    def get_today_quota_summary(self) -> Dict[str, Dict[str, Any]]:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rows = self.conn.execute(
            "SELECT provider, request_count, error_count FROM api_usage_log WHERE usage_date=?",
            (today,),
        ).fetchall()
        counts = {r["provider"]: (int(r["request_count"]), int(r["error_count"])) for r in rows}
        summary: Dict[str, Dict[str, Any]] = {}
        for provider, limits in config.API_QUOTA_LIMITS.items():
            used, errs = counts.get(provider, (0, 0))
            cap = int(limits["daily_hard_cap"])
            summary[provider] = {
                "used": used,
                "errors": errs,
                "daily_hard_cap": cap,
                "remaining": max(0, cap - used),
            }
        return summary

    # ------------------------------------------------------------------
    # ユニバース同期（新規上場・上場廃止の自動検出）
    # ------------------------------------------------------------------
    def sync_universe(self, records: List[Dict[str, Any]], today_str: str) -> Dict[str, Any]:
        """
        市場全体の上場リストを受け取り、新規上場・上場廃止・指数構成変更を同期する。
        records 要素: ticker, name, exchange, cik, is_etf, is_sp500, is_ndx100, is_r2000, sector_en, industry_en
        """
        existing_rows = self.conn.execute(
            "SELECT ticker, status, first_seen_date FROM market_universe"
        ).fetchall()
        existing_map = {r["ticker"]: dict(r) for r in existing_rows}

        now = utc_now_iso()
        incoming_tickers = set()
        new_listings: List[str] = []

        for rec in records:
            ticker = rec["ticker"].upper().strip()
            if not ticker:
                continue
            incoming_tickers.add(ticker)
            prev = existing_map.get(ticker)
            first_seen = prev["first_seen_date"] if prev and prev["first_seen_date"] else today_str
            if prev is None:
                new_listings.append(ticker)

            sector_en = rec.get("sector_en")
            sector_ja = config.normalize_sector_ja(sector_en) if sector_en else None
            industry_en = rec.get("industry_en")
            profile = (
                config.classify_industry_profile(ticker, sector_en, industry_en)
                if (sector_en or industry_en or ticker in config.SPECIAL_INDUSTRY_TICKERS)
                else None
            )

            self.conn.execute(
                """
                INSERT INTO market_universe (
                    ticker, name, exchange, cik, is_etf, is_sp500, is_ndx100, is_r2000,
                    sector_en, sector_ja, industry_en, industry_profile,
                    status, first_seen_date, last_seen_date, delisted_date, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, NULL, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    name = COALESCE(NULLIF(excluded.name, ''), market_universe.name),
                    exchange = COALESCE(NULLIF(excluded.exchange, ''), market_universe.exchange),
                    cik = COALESCE(NULLIF(excluded.cik, ''), market_universe.cik),
                    is_etf = excluded.is_etf,
                    is_sp500 = excluded.is_sp500,
                    is_ndx100 = excluded.is_ndx100,
                    is_r2000 = MAX(market_universe.is_r2000, excluded.is_r2000),
                    sector_en = COALESCE(NULLIF(excluded.sector_en, ''), market_universe.sector_en),
                    sector_ja = COALESCE(NULLIF(excluded.sector_ja, ''), market_universe.sector_ja),
                    industry_en = COALESCE(NULLIF(excluded.industry_en, ''), market_universe.industry_en),
                    industry_profile = COALESCE(NULLIF(excluded.industry_profile, ''), market_universe.industry_profile),
                    status = 'active',
                    last_seen_date = excluded.last_seen_date,
                    delisted_date = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    ticker,
                    rec.get("name") or "",
                    rec.get("exchange") or "",
                    rec.get("cik") or "",
                    1 if rec.get("is_etf") else 0,
                    1 if rec.get("is_sp500") else 0,
                    1 if rec.get("is_ndx100") else 0,
                    1 if rec.get("is_r2000") else 0,
                    sector_en,
                    sector_ja,
                    industry_en,
                    profile,
                    first_seen,
                    today_str,
                    now,
                ),
            )

        # 既存active銘柄で今回リストから消えたものを上場廃止扱い（ただし初回投入時はスキップ）
        delisted: List[str] = []
        if len(incoming_tickers) >= 1000 and existing_map:
            for t, info in existing_map.items():
                if info["status"] == "active" and t not in incoming_tickers:
                    delisted.append(t)
                    self.conn.execute(
                        """
                        UPDATE market_universe
                        SET status='delisted', delisted_date=?, updated_at=?
                        WHERE ticker=?
                        """,
                        (today_str, now, t),
                    )

        self.conn.commit()
        return {
            "total_active": len(incoming_tickers),
            "new_listings": new_listings,
            "delisted": delisted,
            "is_initial_sync": len(existing_map) == 0,
        }

    def update_universe_enrichment(
        self,
        ticker: str,
        sector_en: Optional[str],
        industry_en: Optional[str],
        industry_profile: Optional[str],
        market_cap: Optional[float],
        last_price: Optional[float],
        avg_volume: Optional[float],
    ) -> None:
        sector_ja = config.normalize_sector_ja(sector_en) if sector_en else None
        with self._lock:
            self.conn.execute(
                """
                UPDATE market_universe
                SET sector_en = COALESCE(?, sector_en),
                    sector_ja = COALESCE(?, sector_ja),
                    industry_en = COALESCE(?, industry_en),
                    industry_profile = COALESCE(?, industry_profile),
                    market_cap = COALESCE(?, market_cap),
                    last_price = COALESCE(?, last_price),
                    avg_volume = COALESCE(?, avg_volume),
                    updated_at = ?
                WHERE ticker = ?
                """,
                (
                    sector_en,
                    sector_ja,
                    industry_en,
                    industry_profile,
                    market_cap,
                    last_price,
                    avg_volume,
                    utc_now_iso(),
                    ticker.upper(),
                ),
            )
            self.conn.commit()

    def get_universe_stats(self) -> Dict[str, int]:
        row = self.conn.execute(
            """
            SELECT
                COUNT(*) AS total_all,
                SUM(CASE WHEN status='active' AND is_etf=0 THEN 1 ELSE 0 END) AS active_equities,
                SUM(CASE WHEN status='active' AND is_etf=1 THEN 1 ELSE 0 END) AS active_etfs,
                SUM(CASE WHEN status='active' AND is_sp500=1 THEN 1 ELSE 0 END) AS sp500_count,
                SUM(CASE WHEN status='active' AND is_ndx100=1 THEN 1 ELSE 0 END) AS ndx100_count,
                SUM(CASE WHEN status='active' AND is_etf=0 AND cik != '' THEN 1 ELSE 0 END) AS sec_mapped_equities,
                SUM(CASE WHEN status='delisted' THEN 1 ELSE 0 END) AS delisted_count
            FROM market_universe
            """
        ).fetchone()
        return {k: int(row[k] or 0) for k in row.keys()} if row else {}

    def select_target_tickers(
        self, stage: int = 1, limit: Optional[int] = None, extra_non_index: int = 40
    ) -> List[Dict[str, Any]]:
        """
        段階的対象拡大:
        stage 1: S&P500 + NASDAQ100 + 指数外の注目成長株候補（重複除外）
        stage 2: stage1 + 米国主要1,000銘柄（SEC CIK紐付け済み指数外含む）
        stage 3: SEC紐付け済み米国上場全銘柄（取得可能な全対象）
        """
        rows_idx = self.conn.execute(
            """
            SELECT * FROM market_universe
            WHERE status='active' AND is_etf=0 AND (is_sp500=1 OR is_ndx100=1)
            ORDER BY COALESCE(market_cap, 0) DESC, is_ndx100 DESC, is_sp500 DESC, ticker ASC
            """
        ).fetchall()

        selected: List[Dict[str, Any]] = [dict(r) for r in rows_idx]
        seen = {r["ticker"] for r in selected}

        # 指数外の成長企業も固定リストではなく動的ユニバース（SEC CIK紐付け済み上場株）から自動抽出
        non_index_quota = extra_non_index if stage == 1 else (500 if stage == 2 else 10000)
        if non_index_quota > 0:
            rows_other = self.conn.execute(
                """
                SELECT * FROM market_universe
                WHERE status='active' AND is_etf=0 AND is_sp500=0 AND is_ndx100=0
                  AND cik IS NOT NULL AND cik != ''
                  AND ticker NOT GLOB '*[.^$-]*'
                  AND LENGTH(ticker) <= 4
                ORDER BY COALESCE(market_cap, 0) DESC, last_seen_date DESC, ticker ASC
                LIMIT ?
                """,
                (non_index_quota * 2,),
            ).fetchall()
            for r in rows_other:
                if r["ticker"] in seen:
                    continue
                selected.append(dict(r))
                seen.add(r["ticker"])
                if len(selected) - len(rows_idx) >= non_index_quota:
                    break

        if limit is not None and limit > 0:
            # 指数銘柄と指数外銘柄・11セクターがバランスよく入るよう調整（A始まり偏りを防止）
            if limit < len(selected):
                non_idx_items = [x for x in selected if not x["is_sp500"] and not x["is_ndx100"]]
                idx_items = [x for x in selected if x["is_sp500"] or x["is_ndx100"]]
                non_idx_keep = min(max(8, limit // 5), len(non_idx_items))
                idx_need = max(0, limit - non_idx_keep)

                # 時価総額既知の銘柄を優先し、残りはセクター別にラウンドロビンで均等抽出
                known_cap = [x for x in idx_items if x.get("market_cap")]
                unknown_cap = [x for x in idx_items if not x.get("market_cap")]
                sec_buckets: Dict[str, List[Dict[str, Any]]] = {}
                for x in unknown_cap:
                    sec_buckets.setdefault(x.get("sector_ja") or "未分類", []).append(x)
                interleaved: List[Dict[str, Any]] = []
                while sec_buckets and len(known_cap) + len(interleaved) < idx_need:
                    for sk in list(sec_buckets.keys()):
                        if sec_buckets[sk]:
                            interleaved.append(sec_buckets[sk].pop(0))
                        if not sec_buckets[sk]:
                            del sec_buckets[sk]
                selected = (known_cap + interleaved)[:idx_need] + non_idx_items[:non_idx_keep]

        return selected

    def get_ticker_info(self, ticker: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM market_universe WHERE ticker=?", (ticker.upper().strip(),)
        ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # キャッシュ読み書き
    # ------------------------------------------------------------------
    def _is_fresh(self, fetched_at: Optional[str], ttl_days: int) -> bool:
        if not fetched_at:
            return False
        try:
            dt = datetime.strptime(fetched_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) - dt < timedelta(days=ttl_days)
        except ValueError:
            return False

    def get_sec_cache(self, ticker: str, ignore_ttl: bool = False) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM sec_facts_cache WHERE ticker=?", (ticker.upper(),)
            ).fetchone()
        if not row:
            return None
        if not ignore_ttl and not self._is_fresh(row["fetched_at"], config.CACHE_TTL_DAYS["sec_facts"]):
            return None
        return {
            "ticker": row["ticker"],
            "cik": row["cik"],
            "sic": row["sic"],
            "sic_desc": row["sic_desc"],
            "latest_filing_date": row["latest_filing_date"],
            "latest_form": row["latest_form"],
            "parsed": json.loads(row["parsed_json"]) if row["parsed_json"] else {},
            "fetched_at": row["fetched_at"],
        }

    def save_sec_cache(
        self,
        ticker: str,
        cik: str,
        sic: Optional[str],
        sic_desc: Optional[str],
        latest_filing_date: Optional[str],
        latest_form: Optional[str],
        parsed: Dict[str, Any],
    ) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO sec_facts_cache (
                    ticker, cik, sic, sic_desc, latest_filing_date, latest_form, parsed_json, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    cik=excluded.cik,
                    sic=COALESCE(excluded.sic, sec_facts_cache.sic),
                    sic_desc=COALESCE(excluded.sic_desc, sec_facts_cache.sic_desc),
                    latest_filing_date=COALESCE(excluded.latest_filing_date, sec_facts_cache.latest_filing_date),
                    latest_form=COALESCE(excluded.latest_form, sec_facts_cache.latest_form),
                    parsed_json=excluded.parsed_json,
                    fetched_at=excluded.fetched_at
                """,
                (
                    ticker.upper(),
                    cik,
                    sic,
                    sic_desc,
                    latest_filing_date,
                    latest_form,
                    json.dumps(parsed, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )
            self.conn.commit()

    def get_yahoo_cache(self, ticker: str, ignore_ttl: bool = False) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM yahoo_summary_cache WHERE ticker=?", (ticker.upper(),)
            ).fetchone()
        if not row:
            return None
        if not ignore_ttl and not self._is_fresh(row["fetched_at"], config.CACHE_TTL_DAYS["yahoo_summary"]):
            return None
        return {
            "summary": json.loads(row["summary_json"]) if row["summary_json"] else {},
            "fetched_at": row["fetched_at"],
        }

    def save_yahoo_cache(self, ticker: str, summary: Dict[str, Any]) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO yahoo_summary_cache (ticker, summary_json, fetched_at)
                VALUES (?, ?, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    summary_json=excluded.summary_json,
                    fetched_at=excluded.fetched_at
                """,
                (ticker.upper(), json.dumps(summary, ensure_ascii=False), utc_now_iso()),
            )
            self.conn.commit()

    def get_price_cache(self, ticker: str, max_age_hours: int = 18) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM price_cache WHERE ticker=?", (ticker.upper(),)
            ).fetchone()
        if not row:
            return None
        if max_age_hours > 0 and row["fetched_at"]:
            try:
                dt = datetime.strptime(row["fetched_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - dt > timedelta(hours=max_age_hours):
                    return None
            except ValueError:
                return None
        return {
            "last_bar_date": row["last_bar_date"],
            "bars": json.loads(row["bars_json"]) if row["bars_json"] else [],
            "meta": json.loads(row["meta_json"]) if row["meta_json"] else {},
            "fetched_at": row["fetched_at"],
        }

    def save_price_cache(
        self, ticker: str, last_bar_date: str, bars: List[Dict[str, Any]], meta: Dict[str, Any]
    ) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO price_cache (ticker, last_bar_date, bars_json, meta_json, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    last_bar_date=excluded.last_bar_date,
                    bars_json=excluded.bars_json,
                    meta_json=excluded.meta_json,
                    fetched_at=excluded.fetched_at
                """,
                (
                    ticker.upper(),
                    last_bar_date,
                    json.dumps(bars),
                    json.dumps(meta, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )
            self.conn.commit()

    # ------------------------------------------------------------------
    # マクロ指標（FRED）
    # ------------------------------------------------------------------
    def save_macro_series(self, series_id: str, obs_date: str, value: float, source: str) -> None:
        self.conn.execute(
            """
            INSERT INTO macro_indicators (series_id, obs_date, value, source, fetched_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(series_id, obs_date) DO UPDATE SET
                value=excluded.value,
                source=excluded.source,
                fetched_at=excluded.fetched_at
            """,
            (series_id, obs_date, value, source, utc_now_iso()),
        )
        self.conn.commit()

    def get_latest_macro(self) -> Dict[str, Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT m1.series_id, m1.obs_date, m1.value, m1.source, m1.fetched_at
            FROM macro_indicators m1
            INNER JOIN (
                SELECT series_id, MAX(obs_date) AS max_date
                FROM macro_indicators
                GROUP BY series_id
            ) m2 ON m1.series_id = m2.series_id AND m1.obs_date = m2.max_date
            """
        ).fetchall()
        return {r["series_id"]: dict(r) for r in rows}

    # ------------------------------------------------------------------
    # 日次スナップショット＆前日・前週・前月比較＆ランキング履歴
    # ------------------------------------------------------------------
    def save_daily_snapshots(self, trade_date: str, items: List[Dict[str, Any]]) -> None:
        now = utc_now_iso()
        for item in items:
            self.conn.execute(
                """
                INSERT INTO daily_snapshots (
                    trade_date, ticker, total_score, funda_score, tech_score,
                    tenbagger_score, rank_grade, data_coverage, confidence,
                    price, market_cap, risk_level, sector_ja, industry_profile,
                    is_new_discovery, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_date, ticker) DO UPDATE SET
                    total_score=excluded.total_score,
                    funda_score=excluded.funda_score,
                    tech_score=excluded.tech_score,
                    tenbagger_score=excluded.tenbagger_score,
                    rank_grade=excluded.rank_grade,
                    data_coverage=excluded.data_coverage,
                    confidence=excluded.confidence,
                    price=excluded.price,
                    market_cap=excluded.market_cap,
                    risk_level=excluded.risk_level,
                    sector_ja=excluded.sector_ja,
                    industry_profile=excluded.industry_profile,
                    is_new_discovery=excluded.is_new_discovery,
                    payload_json=excluded.payload_json,
                    created_at=excluded.created_at
                """,
                (
                    trade_date,
                    item["ticker"],
                    item["scores"]["total"],
                    item["scores"]["fundamental"],
                    item["scores"]["technical"],
                    item["tenbagger"]["score"],
                    item["scores"]["grade"],
                    item["data_quality"]["coverage_pct"],
                    item["data_quality"]["confidence"],
                    item["price"].get("current"),
                    item["profile"].get("market_cap"),
                    item["risk"]["level"],
                    item["profile"].get("sector_ja"),
                    item["profile"].get("industry_profile"),
                    1 if item.get("discovery", {}).get("is_new_discovery") else 0,
                    json.dumps(item, ensure_ascii=False),
                    now,
                ),
            )
        self.conn.commit()

    def get_historical_comparison(self, current_trade_date: str) -> Dict[str, Dict[str, Any]]:
        """
        各銘柄について、前営業日(1D)・約1週間前(1W)・約1ヶ月前(1M)のスナップショットと、
        過去に登場歴があるか（新規発掘判定用）を返す。
        """
        dates_rows = self.conn.execute(
            """
            SELECT DISTINCT trade_date FROM daily_snapshots
            WHERE trade_date < ?
            ORDER BY trade_date DESC
            """,
            (current_trade_date,),
        ).fetchall()
        prev_dates = [r["trade_date"] for r in dates_rows]

        prev_1d_date = prev_dates[0] if len(prev_dates) >= 1 else None
        prev_1w_date = prev_dates[min(4, len(prev_dates) - 1)] if len(prev_dates) >= 2 else None
        prev_1m_date = prev_dates[min(19, len(prev_dates) - 1)] if len(prev_dates) >= 5 else None

        def load_date_map(d: Optional[str]) -> Dict[str, Dict[str, Any]]:
            if not d:
                return {}
            rows = self.conn.execute(
                """
                SELECT ticker, total_score, funda_score, tech_score, price, rank_grade
                FROM daily_snapshots WHERE trade_date=?
                """,
                (d,),
            ).fetchall()
            return {r["ticker"]: dict(r) for r in rows}

        seen_before_rows = self.conn.execute(
            "SELECT DISTINCT ticker FROM daily_snapshots WHERE trade_date < ?",
            (current_trade_date,),
        ).fetchall()

        return {
            "dates": {"prev_1d": prev_1d_date, "prev_1w": prev_1w_date, "prev_1m": prev_1m_date},
            "prev_1d": load_date_map(prev_1d_date),
            "prev_1w": load_date_map(prev_1w_date),
            "prev_1m": load_date_map(prev_1m_date),
            "seen_before": {r["ticker"] for r in seen_before_rows},
        }

    def get_previous_ranking_positions(self, current_trade_date: str) -> Tuple[Optional[str], Dict[str, Dict[str, int]]]:
        """直前営業日の20ランキング順位マップ {ranking_id: {ticker: rank_pos}} を返す。"""
        row = self.conn.execute(
            "SELECT MAX(trade_date) AS prev_date FROM ranking_history WHERE trade_date < ?",
            (current_trade_date,),
        ).fetchone()
        prev_date = row["prev_date"] if row and row["prev_date"] else None
        if not prev_date:
            return None, {}
        rows = self.conn.execute(
            "SELECT ranking_id, ticker, rank_pos FROM ranking_history WHERE trade_date=?",
            (prev_date,),
        ).fetchall()
        result: Dict[str, Dict[str, int]] = {}
        for r in rows:
            result.setdefault(r["ranking_id"], {})[r["ticker"]] = int(r["rank_pos"])
        return prev_date, result

    def save_ranking_history(self, trade_date: str, rankings: Dict[str, Dict[str, Any]]) -> None:
        self.conn.execute("DELETE FROM ranking_history WHERE trade_date=?", (trade_date,))
        for rid, rdata in rankings.items():
            for idx, entry in enumerate(rdata.get("items", []), start=1):
                self.conn.execute(
                    """
                    INSERT INTO ranking_history(trade_date, ranking_id, ticker, rank_pos, metric_value, score)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trade_date,
                        rid,
                        entry["ticker"],
                        idx,
                        entry.get("sort_value"),
                        entry.get("total_score"),
                    ),
                )
        self.conn.commit()

    def get_latest_successful_payloads(self) -> Tuple[Optional[str], List[Dict[str, Any]]]:
        """取得障害時のフォールバック用：最新正常日のスナップショット一覧を返す。"""
        row = self.conn.execute("SELECT MAX(trade_date) AS d FROM daily_snapshots").fetchone()
        if not row or not row["d"]:
            return None, []
        d = row["d"]
        rows = self.conn.execute(
            "SELECT payload_json FROM daily_snapshots WHERE trade_date=? ORDER BY total_score DESC",
            (d,),
        ).fetchall()
        return d, [json.loads(r["payload_json"]) for r in rows if r["payload_json"]]

    def start_pipeline_run(self, trade_date: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO pipeline_runs(trade_date, started_at, status) VALUES(?, ?, 'running')",
            (trade_date, utc_now_iso()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_pipeline_run(
        self,
        run_id: int,
        status: str,
        universe_count: int,
        analyzed_count: int,
        new_listings_count: int,
        delisted_count: int,
        sources: Dict[str, Any],
        error_summary: str = "",
    ) -> None:
        self.conn.execute(
            """
            UPDATE pipeline_runs
            SET finished_at=?, status=?, universe_count=?, analyzed_count=?,
                new_listings_count=?, delisted_count=?, sources_json=?, error_summary=?
            WHERE run_id=?
            """,
            (
                utc_now_iso(),
                status,
                universe_count,
                analyzed_count,
                new_listings_count,
                delisted_count,
                json.dumps(sources, ensure_ascii=False),
                error_summary,
                run_id,
            ),
        )
        self.conn.commit()

    def has_completed_run(self, trade_date: str) -> bool:
        """指定営業日の正常完了（success / partial）済み実行があるかを判定（重複実行防止）。"""
        with self._lock:
            row = self.conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM pipeline_runs
                WHERE trade_date=? AND status IN ('success', 'partial') AND analyzed_count > 0
                """,
                (trade_date,),
            ).fetchone()
        return bool(row and int(row["cnt"]) > 0)

    def get_recent_runs(self, limit: int = 10) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM pipeline_runs ORDER BY run_id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
