"""
FundaLens データ取得基盤 (feeds.py)

完全無料（月額0円）の実際の市場データソースを統合取得するモジュール。
優先データソース:
1. NasdaqTrader 公式ディレクトリ (米国全上場銘柄: NASDAQ / NYSE / NYSE American)
2. SEC EDGAR 公式 API (company_tickers_exchange / submissions / companyfacts XBRL)
3. FRED 公式データ (DGS10 / FEDFUNDS / T10Y2Y / VIXCLS / BAMLH0A0HYM2)
4. 指数構成リスト (S&P 500 公式公開CSV / NASDAQ 100)
5. Yahoo Finance 公開エンドポイント (日足OHLCV・決算サプライズ・業績予想修正・セクター業種)
6. オプション無料API拡張 (Finnhub / FMP / Alpha Vantage: 無料キー設定時のみ・ハード上限付き)

※ 将来的に有料API (Polygon / Tiingo / FMP Pro 等) へ移行しやすいプロバイダー分離設計。
"""

from __future__ import annotations

import csv
import gzip
import http.cookiejar
import io
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple

import config
from storage import FundaLensDB, utc_now_iso


# ------------------------------------------------------------------
# レート制御 & 安全HTTPクライアント
# ------------------------------------------------------------------
class RateLimiter:
    """プロバイダー別のレート制限をスレッドセーフに制御（SECは0.15秒以上の待機を厳守）。"""

    def __init__(self) -> None:
        self._locks: Dict[str, threading.Lock] = {}
        self._last_ts: Dict[str, float] = {}
        self._global_lock = threading.Lock()

    def wait(self, provider: str) -> None:
        cfg = config.API_QUOTA_LIMITS.get(provider, {})
        rate = float(cfg.get("per_sec", 2.0))
        min_interval = max(float(cfg.get("min_interval_sec", 0.0)), 1.0 / max(rate, 0.05))
        if provider == "sec":
            min_interval = max(min_interval, 0.16)  # SEC公式10req/sに対し常に0.15秒超を保証
        with self._global_lock:
            if provider not in self._locks:
                self._locks[provider] = threading.Lock()
            lock = self._locks[provider]
        with lock:
            now = time.monotonic()
            last = self._last_ts.get(provider, 0.0)
            sleep_sec = min_interval - (now - last)
            if sleep_sec > 0:
                time.sleep(sleep_sec)
            self._last_ts[provider] = time.monotonic()


class DataFeeds:
    """全無料データソースを統合管理するフィードクライアント。"""

    BROWSER_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    def __init__(self, db: FundaLensDB) -> None:
        self.db = db
        self.limiter = RateLimiter()
        self._yahoo_lock = threading.Lock()
        self._yahoo_opener: Optional[urllib.request.OpenerDirector] = None
        self._yahoo_crumb: Optional[str] = None
        self._yahoo_crumb_ts: float = 0.0

    # ------------------------------------------------------------------
    # 汎用HTTP取得（gzip対応・指数バックオフリトライ・クォータ管理）
    # ------------------------------------------------------------------
    def _http_get(
        self,
        url: str,
        provider: str,
        headers: Optional[Dict[str, str]] = None,
        timeout: int = 20,
        retries: int = 3,
        opener: Optional[urllib.request.OpenerDirector] = None,
    ) -> Optional[bytes]:
        if not self.db.can_call_api(provider):
            return None

        req_headers = {
            "Accept-Encoding": "gzip, deflate",
            "User-Agent": self.BROWSER_UA,
        }
        if headers:
            req_headers.update(headers)

        for attempt in range(retries):
            self.limiter.wait(provider)
            req = urllib.request.Request(url, headers=req_headers)
            try:
                if opener is not None:
                    resp_ctx = opener.open(req, timeout=timeout)
                else:
                    resp_ctx = urllib.request.urlopen(req, timeout=timeout)
                with resp_ctx as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                        raw = gzip.decompress(raw)
                    self.db.record_api_call(provider, is_error=False)
                    return raw
            except urllib.error.HTTPError as e:
                self.db.record_api_call(provider, is_error=True)
                if e.code in (404, 400, 403):
                    return None
                if e.code == 429 or e.code >= 500:
                    time.sleep(min(8.0, (1.5 ** (attempt + 1))))
                    continue
                return None
            except Exception:
                self.db.record_api_call(provider, is_error=True)
                if attempt < retries - 1:
                    time.sleep(min(6.0, (1.5 ** (attempt + 1))))
                    continue
                return None
        return None

    def _http_get_json(
        self,
        url: str,
        provider: str,
        headers: Optional[Dict[str, str]] = None,
        timeout: int = 20,
        opener: Optional[urllib.request.OpenerDirector] = None,
    ) -> Optional[Any]:
        raw = self._http_get(url, provider, headers=headers, timeout=timeout, opener=opener)
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return None

    # ------------------------------------------------------------------
    # 1. 米国市場ユニバース全体 + 指数構成取得 (NasdaqTrader + SEC + S&P500 + NDX100)
    # ------------------------------------------------------------------
    def fetch_sp500_map(self) -> Dict[str, Dict[str, str]]:
        """S&P500構成銘柄（GICSセクター・サブ業種付き）を無料公開CSVから取得。"""
        result: Dict[str, Dict[str, str]] = {}
        raw = self._http_get(
            "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv",
            provider="yahoo",
            timeout=15,
        )
        if raw:
            text = raw.decode("utf-8", errors="replace")
            reader = csv.DictReader(io.StringIO(text))
            for row in reader:
                sym = (row.get("Symbol") or "").strip().upper().replace(".", "-")
                if not sym:
                    continue
                result[sym] = {
                    "name": (row.get("Security") or "").strip(),
                    "sector_en": (row.get("GICS Sector") or "").strip(),
                    "industry_en": (row.get("GICS Sub-Industry") or "").strip(),
                    "cik": str(row.get("CIK") or "").strip().zfill(10) if row.get("CIK") else "",
                }
        return result

    def fetch_ndx100_set(self) -> set[str]:
        """NASDAQ 100 構成銘柄を Wikipedia 公開ページから取得。"""
        raw = self._http_get(
            "https://en.wikipedia.org/wiki/Nasdaq-100",
            provider="yahoo",
            timeout=15,
        )
        tickers: set[str] = set()
        if not raw:
            return tickers
        html = raw.decode("utf-8", errors="replace")

        class TableParser(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.in_table = False
                self.table_id = ""
                self.in_tr = False
                self.in_cell = False
                self.current_row: List[str] = []
                self.current_cell: List[str] = []
                self.tables: List[Tuple[str, List[List[str]]]] = []
                self.current_rows: List[List[str]] = []

            def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
                attr_dict = dict(attrs)
                if tag == "table":
                    self.in_table = True
                    self.table_id = attr_dict.get("id") or ""
                    self.current_rows = []
                elif tag == "tr" and self.in_table:
                    self.in_tr = True
                    self.current_row = []
                elif tag in ("td", "th") and self.in_tr:
                    self.in_cell = True
                    self.current_cell = []

            def handle_endtag(self, tag: str) -> None:
                if tag in ("td", "th") and self.in_cell:
                    self.in_cell = False
                    self.current_row.append("".join(self.current_cell).strip())
                elif tag == "tr" and self.in_tr:
                    self.in_tr = False
                    if self.current_row:
                        self.current_rows.append(self.current_row)
                elif tag == "table" and self.in_table:
                    self.in_table = False
                    self.tables.append((self.table_id, self.current_rows))

            def handle_data(self, data: str) -> None:
                if self.in_cell:
                    self.current_cell.append(data)

        parser = TableParser()
        parser.feed(html)
        for tid, rows in parser.tables:
            if not rows:
                continue
            header = [h.lower() for h in rows[0]]
            ticker_col = None
            for i, h in enumerate(header):
                if "ticker" in h or "symbol" in h:
                    ticker_col = i
                    break
            if tid == "constituents" or (ticker_col is not None and 90 <= len(rows) <= 120):
                col = ticker_col if ticker_col is not None else 0
                for r in rows[1:]:
                    if col < len(r):
                        sym = re.sub(r"[^A-Z0-9.-]", "", r[col].upper()).replace(".", "-")
                        if 1 <= len(sym) <= 6:
                            tickers.add(sym)
                if len(tickers) >= 80:
                    break
        return tickers

    def fetch_sec_ticker_map(self) -> Dict[str, Dict[str, str]]:
        """SEC EDGAR 公式 company_tickers_exchange.json から全銘柄のCIKと取引所を取得。"""
        data = self._http_get_json(
            "https://www.sec.gov/files/company_tickers_exchange.json",
            provider="sec",
            headers={"User-Agent": config.SEC_USER_AGENT},
            timeout=25,
        )
        mapping: Dict[str, Dict[str, str]] = {}
        if data and "fields" in data and "data" in data:
            fields = data["fields"]
            idx_cik = fields.index("cik")
            idx_name = fields.index("name")
            idx_ticker = fields.index("ticker")
            idx_ex = fields.index("exchange")
            for row in data["data"]:
                t = str(row[idx_ticker] or "").strip().upper().replace(".", "-")
                if not t:
                    continue
                cik = str(row[idx_cik]).strip().zfill(10)
                mapping[t] = {
                    "cik": cik,
                    "name": str(row[idx_name] or "").strip(),
                    "exchange": str(row[idx_ex] or "").strip(),
                }
        return mapping

    def fetch_market_universe(self) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """
        米国市場全体（NASDAQ / NYSE / NYSE American 等）の最新上場一覧を取得。
        NasdaqTrader公式 + SEC公式CIK + S&P500 + NASDAQ100 を重複排除して統合。
        """
        records_map: Dict[str, Dict[str, Any]] = {}
        sources_status: Dict[str, Any] = {}

        # 1) NasdaqTrader: NASDAQ上場一覧
        raw_nasdaq = self._http_get(
            "https://www.nasdaqtrader.com/dynamic/symdir/nasdaqlisted.txt",
            provider="yahoo",
            timeout=20,
        )
        nasdaq_count = 0
        if raw_nasdaq:
            lines = raw_nasdaq.decode("utf-8", errors="replace").splitlines()
            for line in lines[1:]:
                if line.startswith("File Creation Time"):
                    continue
                parts = line.split("|")
                if len(parts) < 7:
                    continue
                sym = parts[0].strip().upper().replace(".", "-")
                name = parts[1].strip()
                test_issue = parts[3].strip().upper()
                is_etf = parts[6].strip().upper() == "Y"
                if not sym or test_issue == "Y" or "$" in sym:
                    continue
                records_map[sym] = {
                    "ticker": sym,
                    "name": name,
                    "exchange": "NASDAQ",
                    "cik": "",
                    "is_etf": is_etf,
                    "is_sp500": False,
                    "is_ndx100": False,
                    "is_r2000": False,
                    "sector_en": None,
                    "industry_en": None,
                }
                nasdaq_count += 1
        sources_status["nasdaqtrader_nasdaq"] = nasdaq_count

        # 2) NasdaqTrader: NYSE / NYSE American / ARCA 等
        ex_code_map = {
            "N": "NYSE",
            "A": "NYSE American",
            "P": "NYSE Arca",
            "Z": "CBOE BZX",
            "V": "IEX",
        }
        raw_other = self._http_get(
            "https://www.nasdaqtrader.com/dynamic/symdir/otherlisted.txt",
            provider="yahoo",
            timeout=20,
        )
        other_count = 0
        if raw_other:
            lines = raw_other.decode("utf-8", errors="replace").splitlines()
            for line in lines[1:]:
                if line.startswith("File Creation Time"):
                    continue
                parts = line.split("|")
                if len(parts) < 7:
                    continue
                sym = parts[0].strip().upper().replace(".", "-")
                name = parts[1].strip()
                ex_code = parts[2].strip().upper()
                is_etf = parts[4].strip().upper() == "Y"
                test_issue = parts[6].strip().upper()
                if not sym or test_issue == "Y" or "$" in sym:
                    continue
                if sym not in records_map:
                    records_map[sym] = {
                        "ticker": sym,
                        "name": name,
                        "exchange": ex_code_map.get(ex_code, ex_code or "US"),
                        "cik": "",
                        "is_etf": is_etf,
                        "is_sp500": False,
                        "is_ndx100": False,
                        "is_r2000": False,
                        "sector_en": None,
                        "industry_en": None,
                    }
                    other_count += 1
        sources_status["nasdaqtrader_other"] = other_count

        # 3) SEC EDGAR CIK マッピング
        sec_map = self.fetch_sec_ticker_map()
        sources_status["sec_tickers"] = len(sec_map)
        for sym, info in sec_map.items():
            if sym in records_map:
                records_map[sym]["cik"] = info["cik"]
                if not records_map[sym]["name"]:
                    records_map[sym]["name"] = info["name"]
            elif info["exchange"] in ("Nasdaq", "NYSE", "NYSE American", "CBOE"):
                records_map[sym] = {
                    "ticker": sym,
                    "name": info["name"],
                    "exchange": info["exchange"].upper() if info["exchange"] == "Nasdaq" else info["exchange"],
                    "cik": info["cik"],
                    "is_etf": False,
                    "is_sp500": False,
                    "is_ndx100": False,
                    "is_r2000": False,
                    "sector_en": None,
                    "industry_en": None,
                }

        # 4) S&P 500 構成銘柄（GICSセクター・業種）
        sp500_map = self.fetch_sp500_map()
        sources_status["sp500"] = len(sp500_map)
        for sym, info in sp500_map.items():
            if sym not in records_map:
                records_map[sym] = {
                    "ticker": sym,
                    "name": info["name"],
                    "exchange": "US",
                    "cik": info.get("cik", ""),
                    "is_etf": False,
                    "is_sp500": True,
                    "is_ndx100": False,
                    "is_r2000": False,
                    "sector_en": info["sector_en"],
                    "industry_en": info["industry_en"],
                }
            else:
                records_map[sym]["is_sp500"] = True
                records_map[sym]["sector_en"] = info["sector_en"] or records_map[sym]["sector_en"]
                records_map[sym]["industry_en"] = info["industry_en"] or records_map[sym]["industry_en"]
                if not records_map[sym]["cik"] and info.get("cik"):
                    records_map[sym]["cik"] = info["cik"]

        # 5) NASDAQ 100 構成銘柄
        ndx100_set = self.fetch_ndx100_set()
        sources_status["ndx100"] = len(ndx100_set)
        for sym in ndx100_set:
            if sym in records_map:
                records_map[sym]["is_ndx100"] = True

        return list(records_map.values()), sources_status

    # ------------------------------------------------------------------
    # 2. FRED マクロ経済・金利指標（キー不要CSV / キーありAPI自動切替）
    # ------------------------------------------------------------------
    MACRO_SERIES = {
        "DGS10": "米国10年債利回り (%)",
        "FEDFUNDS": "FF金利 (%)",
        "T10Y2Y": "10年-2年債利回り差 (%)",
        "VIXCLS": "VIX 恐怖指数",
        "BAMLH0A0HYM2": "ハイイールド債スプレッド (%)",
    }

    def fetch_macro_indicators(self) -> Dict[str, Dict[str, Any]]:
        """FRED から最新の金利・経済指標を取得してDBへ保存する（遅延時は自動フォールバック）。"""
        results: Dict[str, Dict[str, Any]] = {}
        fred_csv_failures = 0
        for series_id, label in self.MACRO_SERIES.items():
            obs_date: Optional[str] = None
            obs_val: Optional[float] = None
            source_label = "FRED 公式CSV"

            if config.FRED_API_KEY:
                url = (
                    f"https://api.stlouisfed.org/fred/series/observations"
                    f"?series_id={series_id}&api_key={config.FRED_API_KEY}"
                    f"&file_type=json&sort_order=desc&limit=10"
                )
                data = self._http_get_json(url, provider="fred", timeout=10)
                if data and "observations" in data:
                    source_label = "FRED 公式API"
                    for obs in data["observations"]:
                        v = obs.get("value")
                        if v and v != ".":
                            try:
                                obs_val = float(v)
                                obs_date = obs.get("date")
                                break
                            except ValueError:
                                continue
            if obs_val is None and fred_csv_failures < 2:
                url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd=2025-01-01"
                raw = self._http_get(url, provider="fred", timeout=6, retries=1)
                if raw:
                    lines = raw.decode("utf-8", errors="replace").splitlines()
                    for line in reversed(lines[1:]):
                        parts = line.split(",")
                        if len(parts) >= 2 and parts[1] and parts[1].strip() != ".":
                            try:
                                obs_val = float(parts[1].strip())
                                obs_date = parts[0].strip()
                                break
                            except ValueError:
                                continue
                else:
                    fred_csv_failures += 1

            if obs_val is not None and obs_date:
                self.db.save_macro_series(series_id, obs_date, obs_val, source_label)
                results[series_id] = {
                    "series_id": series_id,
                    "label": label,
                    "obs_date": obs_date,
                    "value": obs_val,
                    "source": source_label,
                }

        # FREDが一時的に応答遅延した場合、米国10年債(^TNX)とVIX(^VIX)はYahoo実測値で即時補完
        yf_macro_fallback = {
            "DGS10": ("^TNX", 1.0, "Yahoo Finance (^TNX 米国10年債利回り実測)"),
            "VIXCLS": ("^VIX", 1.0, "Yahoo Finance (^VIX 実測)"),
            "FEDFUNDS": ("^IRX", 1.0, "Yahoo Finance (^IRX 米国13週TB利回り代替)"),
        }
        for series_id, (yf_sym, scale, src_lbl) in yf_macro_fallback.items():
            if series_id not in results:
                pc = self.fetch_price_history(yf_sym, range_str="1mo", max_age_hours=12)
                if pc and pc.get("bars"):
                    last_bar = pc["bars"][-1]
                    val = round(float(last_bar["close"]) * scale, 2)
                    dt_s = last_bar["date"]
                    self.db.save_macro_series(series_id, dt_s, val, src_lbl)
                    results[series_id] = {
                        "series_id": series_id,
                        "label": self.MACRO_SERIES[series_id],
                        "obs_date": dt_s,
                        "value": val,
                        "source": src_lbl,
                    }

        # 取得失敗項目はDBの前回正常値を維持
        cached = self.db.get_latest_macro()
        for series_id, label in self.MACRO_SERIES.items():
            if series_id not in results and series_id in cached:
                c = cached[series_id]
                results[series_id] = {
                    "series_id": series_id,
                    "label": label,
                    "obs_date": c["obs_date"],
                    "value": c["value"],
                    "source": c["source"] + " (キャッシュ)",
                }
        return results

    # ------------------------------------------------------------------
    # 3. SEC EDGAR 公式財務諸表 (submissions + companyfacts XBRL)
    # ------------------------------------------------------------------
    # US-GAAP / IFRS タグ優先度マップ
    SEC_CONCEPTS: Dict[str, List[Tuple[str, str]]] = {
        "revenue": [
            ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
            ("us-gaap", "Revenues"),
            ("us-gaap", "SalesRevenueNet"),
            ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax"),
            ("us-gaap", "InterestAndDividendIncomeOperating"),
            ("us-gaap", "RevenuesNetOfInterestExpense"),
            ("ifrs-full", "Revenue"),
        ],
        "gross_profit": [
            ("us-gaap", "GrossProfit"),
            ("ifrs-full", "GrossProfit"),
        ],
        "cost_of_revenue": [
            ("us-gaap", "CostOfRevenue"),
            ("us-gaap", "CostOfGoodsAndServicesSold"),
            ("us-gaap", "CostOfGoodsSold"),
            ("ifrs-full", "CostOfSales"),
        ],
        "operating_income": [
            ("us-gaap", "OperatingIncomeLoss"),
            ("ifrs-full", "ProfitLossFromOperatingActivities"),
        ],
        "net_income": [
            ("us-gaap", "NetIncomeLoss"),
            ("us-gaap", "ProfitLoss"),
            ("ifrs-full", "ProfitLossAttributableToOwnersOfParent"),
            ("ifrs-full", "ProfitLoss"),
        ],
        "eps_diluted": [
            ("us-gaap", "EarningsPerShareDiluted"),
            ("us-gaap", "EarningsPerShareBasic"),
            ("ifrs-full", "DilutedEarningsLossPerShare"),
            ("ifrs-full", "BasicEarningsLossPerShare"),
        ],
        "rd_expense": [
            ("us-gaap", "ResearchAndDevelopmentExpense"),
            ("us-gaap", "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost"),
        ],
        "sga_expense": [
            ("us-gaap", "SellingGeneralAndAdministrativeExpense"),
        ],
        "operating_cf": [
            ("us-gaap", "NetCashProvidedByUsedInOperatingActivities"),
            ("us-gaap", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"),
            ("ifrs-full", "CashFlowsFromUsedInOperatingActivities"),
        ],
        "capex": [
            ("us-gaap", "PaymentsToAcquirePropertyPlantAndEquipment"),
            ("us-gaap", "PaymentsToAcquireProductiveAssets"),
            ("us-gaap", "CapitalExpendituresIncurredButNotYetPaid"),
            ("ifrs-full", "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"),
        ],
        "sbc": [
            ("us-gaap", "ShareBasedCompensation"),
            ("us-gaap", "AllocatedShareBasedCompensationExpense"),
        ],
        "depreciation": [
            ("us-gaap", "DepreciationDepletionAndAmortization"),
            ("us-gaap", "DepreciationAndAmortization"),
            ("us-gaap", "Depreciation"),
        ],
        "total_assets": [
            ("us-gaap", "Assets"),
            ("ifrs-full", "Assets"),
        ],
        "current_assets": [
            ("us-gaap", "AssetsCurrent"),
            ("ifrs-full", "CurrentAssets"),
        ],
        "current_liabilities": [
            ("us-gaap", "LiabilitiesCurrent"),
            ("ifrs-full", "CurrentLiabilities"),
        ],
        "total_liabilities": [
            ("us-gaap", "Liabilities"),
            ("ifrs-full", "Liabilities"),
        ],
        "equity": [
            ("us-gaap", "StockholdersEquity"),
            ("us-gaap", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
            ("ifrs-full", "EquityAttributableToOwnersOfParent"),
            ("ifrs-full", "Equity"),
        ],
        "retained_earnings": [
            ("us-gaap", "RetainedEarningsAccumulatedDeficit"),
            ("ifrs-full", "RetainedEarnings"),
        ],
        "cash": [
            ("us-gaap", "CashAndCashEquivalentsAtCarryingValue"),
            ("us-gaap", "CashCashEquivalentsAndShortTermInvestments"),
            ("ifrs-full", "CashAndCashEquivalents"),
        ],
        "short_term_investments": [
            ("us-gaap", "ShortTermInvestments"),
            ("us-gaap", "MarketableSecuritiesCurrent"),
            ("us-gaap", "AvailableForSaleSecuritiesDebtSecuritiesCurrent"),
        ],
        "long_term_debt": [
            ("us-gaap", "LongTermDebtNoncurrent"),
            ("us-gaap", "LongTermDebt"),
            ("us-gaap", "LongTermDebtAndCapitalLeaseObligations"),
            ("ifrs-full", "NoncurrentFinancialLiabilities"),
        ],
        "short_term_debt": [
            ("us-gaap", "ShortTermBorrowings"),
            ("us-gaap", "LongTermDebtCurrent"),
            ("us-gaap", "DebtCurrent"),
        ],
        "receivables": [
            ("us-gaap", "AccountsReceivableNetCurrent"),
            ("us-gaap", "ReceivablesNetCurrent"),
        ],
        "inventory": [
            ("us-gaap", "InventoryNet"),
            ("ifrs-full", "Inventories"),
        ],
        "ppe_net": [
            ("us-gaap", "PropertyPlantAndEquipmentNet"),
            ("ifrs-full", "PropertyPlantAndEquipment"),
        ],
        "shares": [
            ("us-gaap", "WeightedAverageNumberOfDilutedSharesOutstanding"),
            ("us-gaap", "CommonStockSharesOutstanding"),
            ("dei", "EntityCommonStockSharesOutstanding"),
        ],
    }

    FLOW_METRICS = {
        "revenue", "gross_profit", "cost_of_revenue", "operating_income",
        "net_income", "eps_diluted", "rd_expense", "sga_expense",
        "operating_cf", "capex", "sbc", "depreciation",
    }

    @staticmethod
    def _parse_date_days(start_str: Optional[str], end_str: Optional[str]) -> Optional[int]:
        if not start_str or not end_str:
            return None
        try:
            d1 = datetime.strptime(start_str[:10], "%Y-%m-%d")
            d2 = datetime.strptime(end_str[:10], "%Y-%m-%d")
            return (d2 - d1).days
        except ValueError:
            return None

    def _extract_sec_series(
        self, facts: Dict[str, Any], metric_key: str
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        companyfacts JSON から、年次（10-K/20-F）と単体四半期（10-Q: ~90日期間）の
        時系列リスト（日付降順・重複排除）を抽出する。
        """
        candidates = self.SEC_CONCEPTS.get(metric_key, [])
        is_flow = metric_key in self.FLOW_METRICS
        annual_by_end: Dict[str, Dict[str, Any]] = {}
        quarter_by_end: Dict[str, Dict[str, Any]] = {}

        # 優先順位の高いタグを先に採用しつつ、欠けている古い年度を別タグで補完
        for priority, (taxonomy, tag) in enumerate(candidates):
            concept = facts.get(taxonomy, {}).get(tag)
            if not concept:
                continue
            units_dict = concept.get("units", {})
            unit_list = None
            if metric_key == "eps_diluted":
                for ukey in ("USD/shares", "USD / shares"):
                    if ukey in units_dict:
                        unit_list = units_dict[ukey]
                        break
            elif metric_key == "shares":
                unit_list = units_dict.get("shares")
            else:
                unit_list = units_dict.get("USD")
            if not unit_list:
                # 最初の数値ユニットにフォールバック
                for v in units_dict.values():
                    if isinstance(v, list) and v:
                        unit_list = v
                        break
            if not unit_list:
                continue

            for item in unit_list:
                val = item.get("val")
                end = item.get("end")
                form = str(item.get("form") or "")
                filed = str(item.get("filed") or "")
                if val is None or not end:
                    continue
                if form not in ("10-K", "10-K/A", "20-F", "20-F/A", "10-Q", "10-Q/A", "6-K"):
                    continue

                if is_flow:
                    days = self._parse_date_days(item.get("start"), end)
                    if days is None:
                        continue
                    is_annual = form.startswith(("10-K", "20-F")) and 320 <= days <= 400
                    is_quarter = 70 <= days <= 115
                else:
                    # バランスシート項目は時点値
                    is_annual = form.startswith(("10-K", "20-F"))
                    is_quarter = form.startswith(("10-Q", "10-K", "20-F"))

                entry = {
                    "end": end[:10],
                    "val": float(val),
                    "form": form,
                    "filed": filed[:10],
                    "fy": item.get("fy"),
                    "fp": item.get("fp"),
                    "priority": priority,
                }

                if is_annual:
                    year_key = end[:7]  # YYYY-MM単位で同一決算期を名寄せ
                    prev = annual_by_end.get(year_key)
                    if prev is None or (
                        entry["priority"] < prev["priority"]
                        or (entry["priority"] == prev["priority"] and entry["filed"] >= prev["filed"])
                    ):
                        annual_by_end[year_key] = entry

                if is_quarter:
                    q_key = end[:7]
                    prev_q = quarter_by_end.get(q_key)
                    if prev_q is None or (
                        entry["priority"] < prev_q["priority"]
                        or (entry["priority"] == prev_q["priority"] and entry["filed"] >= prev_q["filed"])
                    ):
                        quarter_by_end[q_key] = entry

        annual_list = sorted(annual_by_end.values(), key=lambda x: x["end"], reverse=True)[:7]
        quarter_list = sorted(quarter_by_end.values(), key=lambda x: x["end"], reverse=True)[:12]
        return annual_list, quarter_list

    def fetch_sec_financials(
        self, ticker: str, cik: Optional[str], force_refresh: bool = False
    ) -> Optional[Dict[str, Any]]:
        """
        SEC EDGAR 公式APIから財務データを取得（差分キャッシュ対応）。
        submissions で最新決算提出日を確認し、更新がなければキャッシュを即返却。
        """
        if not cik:
            return None
        cik_padded = str(cik).strip().zfill(10)
        cached = self.db.get_sec_cache(ticker, ignore_ttl=False)
        if cached and not force_refresh:
            return cached

        sec_headers = {"User-Agent": config.SEC_USER_AGENT}

        # 1) submissions メタデータ確認（軽量）
        sub = self._http_get_json(
            f"https://data.sec.gov/submissions/CIK{cik_padded}.json",
            provider="sec",
            headers=sec_headers,
            timeout=20,
        )
        sic = None
        sic_desc = None
        latest_filing_date = None
        latest_form = None
        insider_form4_count_90d = 0

        if sub:
            sic = str(sub.get("sic") or "") or None
            sic_desc = str(sub.get("sicDescription") or "") or None
            recent = sub.get("filings", {}).get("recent", {})
            forms = recent.get("form", [])
            dates = recent.get("filingDate", [])
            cutoff_90d = datetime.now(timezone.utc).timestamp() - 90 * 86400
            for f, d in zip(forms, dates):
                if latest_filing_date is None and f in ("10-K", "10-Q", "20-F", "10-K/A", "10-Q/A"):
                    latest_filing_date = d
                    latest_form = f
                if f == "4" and d:
                    try:
                        ts = datetime.strptime(d[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
                        if ts >= cutoff_90d:
                            insider_form4_count_90d += 1
                    except ValueError:
                        pass

        # 古いキャッシュがあっても最新決算提出日が変わっていなければ再利用（差分取得）
        old_cache = self.db.get_sec_cache(ticker, ignore_ttl=True)
        if (
            old_cache
            and not force_refresh
            and latest_filing_date
            and old_cache.get("latest_filing_date") == latest_filing_date
            and old_cache.get("parsed")
        ):
            self.db.save_sec_cache(
                ticker,
                cik_padded,
                sic or old_cache.get("sic"),
                sic_desc or old_cache.get("sic_desc"),
                latest_filing_date,
                latest_form,
                old_cache["parsed"],
            )
            return self.db.get_sec_cache(ticker, ignore_ttl=True)

        # 2) companyfacts XBRL 取得
        cf = self._http_get_json(
            f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik_padded}.json",
            provider="sec",
            headers=sec_headers,
            timeout=30,
        )
        if not cf or "facts" not in cf:
            return old_cache  # 失敗時は前回正常キャッシュを維持

        facts = cf["facts"]
        parsed: Dict[str, Any] = {
            "entity_name": cf.get("entityName"),
            "cik": cik_padded,
            "sic": sic,
            "sic_desc": sic_desc,
            "latest_filing_date": latest_filing_date,
            "latest_form": latest_form,
            "insider_form4_count_90d": insider_form4_count_90d,
            "annual": {},
            "quarterly": {},
        }
        for key in self.SEC_CONCEPTS.keys():
            ann, qtr = self._extract_sec_series(facts, key)
            if ann:
                parsed["annual"][key] = ann
            if qtr:
                parsed["quarterly"][key] = qtr

        # 粗利益が欠損していて売上と売上原価がある場合は正確に計算補完
        if "gross_profit" not in parsed["annual"] and "revenue" in parsed["annual"] and "cost_of_revenue" in parsed["annual"]:
            cost_map = {x["end"][:7]: x["val"] for x in parsed["annual"]["cost_of_revenue"]}
            gp_list = []
            for r in parsed["annual"]["revenue"]:
                c = cost_map.get(r["end"][:7])
                if c is not None:
                    gp_list.append({**r, "val": r["val"] - c})
            if gp_list:
                parsed["annual"]["gross_profit"] = gp_list

        self.db.save_sec_cache(
            ticker, cik_padded, sic, sic_desc, latest_filing_date, latest_form, parsed
        )
        return self.db.get_sec_cache(ticker, ignore_ttl=True)

    # ------------------------------------------------------------------
    # 4. Yahoo Finance 日足株価・出来高・上場来高値判定
    # ------------------------------------------------------------------
    def fetch_price_history(
        self, ticker: str, range_str: str = "2y", max_age_hours: int = 16
    ) -> Optional[Dict[str, Any]]:
        """Yahoo Finance Chart v8 から日足OHLCV履歴を取得（キャッシュ対応）。"""
        cached = self.db.get_price_cache(ticker, max_age_hours=max_age_hours)
        if cached and cached.get("bars"):
            return cached

        sym_enc = urllib.parse.quote(ticker.upper())
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{sym_enc}"
            f"?range={range_str}&interval=1d&includePrePost=false"
        )
        data = self._http_get_json(url, provider="yahoo", timeout=15)
        if not data:
            return self.db.get_price_cache(ticker, max_age_hours=0)

        results = data.get("chart", {}).get("result")
        if not results:
            return self.db.get_price_cache(ticker, max_age_hours=0)

        r0 = results[0]
        meta = r0.get("meta", {})
        timestamps = r0.get("timestamp") or []
        quote = (r0.get("indicators", {}).get("quote") or [{}])[0]
        adj_list = (r0.get("indicators", {}).get("adjclose") or [{}])[0].get("adjclose") or []
        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []
        vols = quote.get("volume") or []

        bars: List[Dict[str, Any]] = []
        for i, ts in enumerate(timestamps):
            c = closes[i] if i < len(closes) else None
            if c is None:
                continue
            dt_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
            bars.append(
                {
                    "date": dt_str,
                    "open": round(float(opens[i]), 4) if i < len(opens) and opens[i] is not None else round(float(c), 4),
                    "high": round(float(highs[i]), 4) if i < len(highs) and highs[i] is not None else round(float(c), 4),
                    "low": round(float(lows[i]), 4) if i < len(lows) and lows[i] is not None else round(float(c), 4),
                    "close": round(float(c), 4),
                    "adj_close": round(float(adj_list[i]), 4) if i < len(adj_list) and adj_list[i] is not None else round(float(c), 4),
                    "volume": int(vols[i]) if i < len(vols) and vols[i] is not None else 0,
                }
            )

        if not bars:
            return self.db.get_price_cache(ticker, max_age_hours=0)

        # 52週高値付近（95%以上）の場合は月足 max で上場来高値も厳密確認
        meta_clean = {
            "symbol": meta.get("symbol"),
            "currency": meta.get("currency"),
            "exchangeName": meta.get("fullExchangeName") or meta.get("exchangeName"),
            "regularMarketPrice": meta.get("regularMarketPrice"),
            "fiftyTwoWeekHigh": meta.get("fiftyTwoWeekHigh"),
            "fiftyTwoWeekLow": meta.get("fiftyTwoWeekLow"),
            "firstTradeDate": meta.get("firstTradeDate"),
            "allTimeHigh": None,
        }
        last_close = bars[-1]["close"]
        w52_high = meta_clean.get("fiftyTwoWeekHigh") or max(b["high"] for b in bars[-252:])
        if w52_high and last_close >= w52_high * 0.94:
            ath = self._fetch_all_time_high(ticker)
            if ath is not None:
                meta_clean["allTimeHigh"] = ath

        last_bar_date = bars[-1]["date"]
        self.db.save_price_cache(ticker, last_bar_date, bars, meta_clean)
        return {
            "last_bar_date": last_bar_date,
            "bars": bars,
            "meta": meta_clean,
            "fetched_at": utc_now_iso(),
        }

    def fetch_price_history_batch(
        self,
        tickers: List[str],
        chunk_size: Optional[int] = None,
        max_age_hours: int = 16,
        force_refresh: bool = False,
    ) -> Dict[str, Optional[Dict[str, Any]]]:
        """
        yfinance（導入時）またはYahoo Chart APIを用い、50〜100銘柄単位のチャンク分割＋
        チャンク間クールダウン＋指数バックオフリトライで日足株価を安全に一括取得する。
        1銘柄・1チャンクの失敗で全体が落ちないフェイルセーフ設計。
        """
        csize = max(50, min(100, chunk_size or config.YFINANCE_CHUNK_SIZE))
        results: Dict[str, Optional[Dict[str, Any]]] = {}
        pending: List[str] = []

        for t in tickers:
            tu = t.upper().strip()
            if not force_refresh:
                cached = self.db.get_price_cache(tu, max_age_hours=max_age_hours)
                if cached and cached.get("bars"):
                    results[tu] = cached
                    continue
            pending.append(tu)

        if not pending:
            return results

        # オプション: yfinance が導入されている場合は50〜100銘柄チャンクで一括DL＋リトライ
        yf_mod = None
        try:
            import yfinance as yf_mod  # type: ignore
        except ImportError:
            yf_mod = None

        chunks = [pending[i : i + csize] for i in range(0, len(pending), csize)]
        for c_idx, chunk in enumerate(chunks, start=1):
            chunk_missing = list(chunk)
            if yf_mod is not None:
                for attempt in range(3):
                    try:
                        df = yf_mod.download(
                            tickers=chunk,
                            period="2y",
                            interval="1d",
                            group_by="ticker",
                            auto_adjust=False,
                            progress=False,
                            threads=True,
                        )
                        still_missing: List[str] = []
                        for sym in chunk:
                            try:
                                sub = df[sym] if len(chunk) > 1 and sym in df.columns.get_level_values(0) else (df if len(chunk) == 1 else None)
                                if sub is None or sub.empty:
                                    still_missing.append(sym)
                                    continue
                                bars: List[Dict[str, Any]] = []
                                for dt_idx, row in sub.dropna(subset=["Close"]).iterrows():
                                    bars.append(
                                        {
                                            "date": dt_idx.strftime("%Y-%m-%d"),
                                            "open": round(float(row["Open"]), 4),
                                            "high": round(float(row["High"]), 4),
                                            "low": round(float(row["Low"]), 4),
                                            "close": round(float(row["Close"]), 4),
                                            "adj_close": round(float(row.get("Adj Close", row["Close"])), 4),
                                            "volume": int(row["Volume"]) if row["Volume"] == row["Volume"] else 0,
                                        }
                                    )
                                if not bars:
                                    still_missing.append(sym)
                                    continue
                                w52_h = max(b["high"] for b in bars[-252:])
                                w52_l = min(b["low"] for b in bars[-252:])
                                meta_clean = {
                                    "symbol": sym,
                                    "fiftyTwoWeekHigh": w52_h,
                                    "fiftyTwoWeekLow": w52_l,
                                    "allTimeHigh": self._fetch_all_time_high(sym) if bars[-1]["close"] >= w52_h * 0.94 else None,
                                }
                                self.db.save_price_cache(sym, bars[-1]["date"], bars, meta_clean)
                                self.db.record_api_call("yahoo", is_error=False)
                                results[sym] = {
                                    "last_bar_date": bars[-1]["date"],
                                    "bars": bars,
                                    "meta": meta_clean,
                                    "fetched_at": utc_now_iso(),
                                }
                            except Exception:
                                still_missing.append(sym)
                        chunk_missing = still_missing
                        break
                    except Exception:
                        self.db.record_api_call("yahoo", is_error=True)
                        time.sleep(min(10.0, 2.0 ** (attempt + 1)))

            # yfinance未導入または個別欠損分は標準HTTP API（レート制限・リトライ付）で安全補完
            for sym in chunk_missing:
                try:
                    results[sym] = self.fetch_price_history(
                        sym, range_str="2y", max_age_hours=0 if force_refresh else max_age_hours
                    )
                except Exception:
                    results[sym] = None

            # チャンク間のレート制限保護クールダウン
            if c_idx < len(chunks):
                time.sleep(1.5)

        return results

    def _fetch_all_time_high(self, ticker: str) -> Optional[float]:
        sym_enc = urllib.parse.quote(ticker.upper())
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym_enc}?range=max&interval=1mo"
        data = self._http_get_json(url, provider="yahoo", timeout=15)
        if not data:
            return None
        results = data.get("chart", {}).get("result")
        if not results:
            return None
        highs = (results[0].get("indicators", {}).get("quote") or [{}])[0].get("high") or []
        valid = [float(h) for h in highs if h is not None and h > 0]
        return round(max(valid), 4) if valid else None

    # ------------------------------------------------------------------
    # 5. Yahoo Finance quoteSummary (業種・決算サプライズ・業績予想修正・バリュエーション)
    # ------------------------------------------------------------------
    def _ensure_yahoo_session(self) -> Tuple[Optional[urllib.request.OpenerDirector], Optional[str]]:
        with self._yahoo_lock:
            now = time.monotonic()
            if self._yahoo_opener and self._yahoo_crumb and (now - self._yahoo_crumb_ts) < 1200:
                return self._yahoo_opener, self._yahoo_crumb

            cj = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
            opener.addheaders = [("User-Agent", self.BROWSER_UA)]
            try:
                opener.open("https://fc.yahoo.com", timeout=10)
            except urllib.error.HTTPError:
                pass
            except Exception:
                return None, None
            try:
                crumb_raw = opener.open(
                    "https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=10
                ).read()
                crumb = crumb_raw.decode("utf-8", errors="replace").strip()
                if crumb and "Too Many Requests" not in crumb:
                    self._yahoo_opener = opener
                    self._yahoo_crumb = crumb
                    self._yahoo_crumb_ts = now
                    return opener, crumb
            except Exception:
                return None, None
        return None, None

    @staticmethod
    def _raw_val(obj: Any) -> Any:
        if isinstance(obj, dict) and "raw" in obj:
            return obj["raw"]
        return obj

    def fetch_yahoo_summary(
        self, ticker: str, force_refresh: bool = False
    ) -> Optional[Dict[str, Any]]:
        """Yahoo Finance quoteSummary から企業プロファイル・決算サプライズ・予想修正を取得。"""
        cached = self.db.get_yahoo_cache(ticker, ignore_ttl=False)
        if cached and not force_refresh:
            return cached

        opener, crumb = self._ensure_yahoo_session()
        if not opener or not crumb:
            return self.db.get_yahoo_cache(ticker, ignore_ttl=True)

        modules = ",".join(
            [
                "assetProfile",
                "summaryDetail",
                "defaultKeyStatistics",
                "financialData",
                "earningsHistory",
                "earningsTrend",
                "calendarEvents",
                "insiderTransactions",
            ]
        )
        sym_enc = urllib.parse.quote(ticker.upper())
        url = (
            f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{sym_enc}"
            f"?modules={modules}&crumb={urllib.parse.quote(crumb)}"
        )
        data = self._http_get_json(url, provider="yahoo", timeout=18, opener=opener)
        if not data:
            return self.db.get_yahoo_cache(ticker, ignore_ttl=True)

        results = data.get("quoteSummary", {}).get("result")
        if not results:
            return self.db.get_yahoo_cache(ticker, ignore_ttl=True)

        r0 = results[0]
        ap = r0.get("assetProfile") or {}
        sd = r0.get("summaryDetail") or {}
        ks = r0.get("defaultKeyStatistics") or {}
        fd = r0.get("financialData") or {}
        cal = r0.get("calendarEvents") or {}

        # 決算サプライズ履歴
        eh_list = []
        for h in (r0.get("earningsHistory") or {}).get("history") or []:
            eh_list.append(
                {
                    "quarter": (h.get("quarter") or {}).get("fmt"),
                    "period": h.get("period"),
                    "eps_estimate": self._raw_val(h.get("epsEstimate")),
                    "eps_actual": self._raw_val(h.get("epsActual")),
                    "eps_diff": self._raw_val(h.get("epsDifference")),
                    "surprise_pct": self._raw_val(h.get("surprisePercent")),
                }
            )

        # 業績予想＆上方/下方修正トレンド
        trends = []
        for tr in (r0.get("earningsTrend") or {}).get("trend") or []:
            eps_est = tr.get("earningsEstimate") or {}
            rev_est = tr.get("revenueEstimate") or {}
            eps_trend = tr.get("epsTrend") or {}
            eps_rev = tr.get("epsRevisions") or {}
            trends.append(
                {
                    "period": tr.get("period"),
                    "end_date": tr.get("endDate"),
                    "growth": self._raw_val(tr.get("growth")),
                    "eps_avg": self._raw_val(eps_est.get("avg")),
                    "eps_year_ago": self._raw_val(eps_est.get("yearAgoEps")),
                    "rev_avg": self._raw_val(rev_est.get("avg")),
                    "rev_growth": self._raw_val(rev_est.get("growth")),
                    "eps_current": self._raw_val(eps_trend.get("current")),
                    "eps_7d_ago": self._raw_val(eps_trend.get("7daysAgo")),
                    "eps_30d_ago": self._raw_val(eps_trend.get("30daysAgo")),
                    "eps_60d_ago": self._raw_val(eps_trend.get("60daysAgo")),
                    "eps_90d_ago": self._raw_val(eps_trend.get("90daysAgo")),
                    "up_last_7d": self._raw_val(eps_rev.get("upLast7days")),
                    "up_last_30d": self._raw_val(eps_rev.get("upLast30days")),
                    "down_last_30d": self._raw_val(eps_rev.get("downLast30days")),
                }
            )

        # 次回決算予定日
        next_earnings_dates = []
        for ed in (cal.get("earnings") or {}).get("earningsDate") or []:
            fmt = ed.get("fmt") if isinstance(ed, dict) else None
            if fmt:
                next_earnings_dates.append(fmt)

        # インサイダー直近取引（大量売却検知用）
        insider_tx = []
        for tx in ((r0.get("insiderTransactions") or {}).get("transactions") or [])[:15]:
            insider_tx.append(
                {
                    "filer": tx.get("filerName"),
                    "relation": tx.get("filerRelation"),
                    "text": tx.get("transactionText"),
                    "date": (tx.get("startDate") or {}).get("fmt"),
                    "shares": self._raw_val(tx.get("shares")),
                    "value": self._raw_val(tx.get("value")),
                }
            )

        summary = {
            "sector_en": ap.get("sector"),
            "industry_en": ap.get("industry"),
            "country": ap.get("country"),
            "website": ap.get("website"),
            "employees": ap.get("fullTimeEmployees"),
            "summary_en": (ap.get("longBusinessSummary") or "")[:600],
            "market_cap": self._raw_val(sd.get("marketCap")),
            "beta": self._raw_val(sd.get("beta")) or self._raw_val(ks.get("beta")),
            "trailing_pe": self._raw_val(sd.get("trailingPE")),
            "forward_pe": self._raw_val(sd.get("forwardPE")) or self._raw_val(ks.get("forwardPE")),
            "peg_ratio": self._raw_val(ks.get("pegRatio")),
            "price_to_book": self._raw_val(ks.get("priceToBook")),
            "price_to_sales": self._raw_val(sd.get("priceToSalesTrailing12Months")),
            "enterprise_value": self._raw_val(ks.get("enterpriseValue")),
            "ev_to_ebitda": self._raw_val(ks.get("enterpriseToEbitda")),
            "ev_to_revenue": self._raw_val(ks.get("enterpriseToRevenue")),
            "dividend_yield": self._raw_val(sd.get("dividendYield")),
            "shares_outstanding": self._raw_val(ks.get("sharesOutstanding")),
            "held_percent_insiders": self._raw_val(ks.get("heldPercentInsiders")),
            "held_percent_institutions": self._raw_val(ks.get("heldPercentInstitutions")),
            "short_percent_float": self._raw_val(ks.get("shortPercentOfFloat")),
            "trailing_eps": self._raw_val(ks.get("trailingEps")),
            "forward_eps": self._raw_val(ks.get("forwardEps")),
            "current_price": self._raw_val(fd.get("currentPrice")),
            "target_mean_price": self._raw_val(fd.get("targetMeanPrice")),
            "target_high_price": self._raw_val(fd.get("targetHighPrice")),
            "target_low_price": self._raw_val(fd.get("targetLowPrice")),
            "recommendation_key": fd.get("recommendationKey"),
            "analyst_count": self._raw_val(fd.get("numberOfAnalystOpinions")),
            "revenue_growth_yf": self._raw_val(fd.get("revenueGrowth")),
            "earnings_growth_yf": self._raw_val(fd.get("earningsGrowth")),
            "gross_margins_yf": self._raw_val(fd.get("grossMargins")),
            "operating_margins_yf": self._raw_val(fd.get("operatingMargins")),
            "profit_margins_yf": self._raw_val(fd.get("profitMargins")),
            "roe_yf": self._raw_val(fd.get("returnOnEquity")),
            "roa_yf": self._raw_val(fd.get("returnOnAssets")),
            "free_cashflow_yf": self._raw_val(fd.get("freeCashflow")),
            "operating_cashflow_yf": self._raw_val(fd.get("operatingCashflow")),
            "total_cash_yf": self._raw_val(fd.get("totalCash")),
            "total_debt_yf": self._raw_val(fd.get("totalDebt")),
            "current_ratio_yf": self._raw_val(fd.get("currentRatio")),
            "ebitda_yf": self._raw_val(fd.get("ebitda")),
            "earnings_history": eh_list,
            "earnings_trend": trends,
            "next_earnings_dates": next_earnings_dates,
            "insider_transactions": insider_tx,
        }
        self.db.save_yahoo_cache(ticker, summary)
        return {"summary": summary, "fetched_at": utc_now_iso()}

    # ------------------------------------------------------------------
    # 6. オプション無料API拡張（キー設定時のみ自動利用・ハード上限保証）
    # ------------------------------------------------------------------
    def fetch_finnhub_earnings_optional(self, ticker: str) -> Optional[List[Dict[str, Any]]]:
        """Finnhub 無料APIキーがある場合、追加の決算サプライズ履歴を取得。"""
        if not config.FINNHUB_API_KEY:
            return None
        url = (
            f"https://finnhub.io/api/v1/stock/earnings"
            f"?symbol={urllib.parse.quote(ticker.upper())}&token={config.FINNHUB_API_KEY}"
        )
        data = self._http_get_json(url, provider="finnhub", timeout=12)
        if not isinstance(data, list):
            return None
        return [
            {
                "quarter": x.get("period"),
                "eps_actual": x.get("actual"),
                "eps_estimate": x.get("estimate"),
                "eps_diff": x.get("surprise"),
                "surprise_pct": (x.get("surprisePercent") / 100.0) if x.get("surprisePercent") is not None else None,
                "source": "Finnhub",
            }
            for x in data[:8]
        ]

    def fetch_fmp_estimates_optional(self, ticker: str) -> Optional[List[Dict[str, Any]]]:
        """FMP 無料APIキーがある場合（日次220上限）、アナリスト予想を補完取得。"""
        if not config.FMP_API_KEY:
            return None
        url = (
            f"https://financialmodelingprep.com/stable/analyst-estimates"
            f"?symbol={urllib.parse.quote(ticker.upper())}&period=annual&limit=4&apikey={config.FMP_API_KEY}"
        )
        data = self._http_get_json(url, provider="fmp", timeout=12)
        return data if isinstance(data, list) else None
