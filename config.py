"""
FundaLens 設定・業種分類・米国市場カレンダー・環境変数管理モジュール
完全無料（月額0円）運用のためのクォータハード上限と安全管理を提供。
"""

from __future__ import annotations

import os
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Dict, List, Optional, Tuple
try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DOCS_DIR = BASE_DIR / "docs"
DIST_DIR = DOCS_DIR  # 後方互換エイリアス
DB_PATH = Path(os.environ.get("FUNDALENS_DB_PATH", str(BASE_DIR / "fundalens.db")))


def load_dotenv(env_path: Optional[Path] = None) -> None:
    """外部ライブラリ非依存で .env ファイルを安全に読み込む。"""
    path = env_path or (BASE_DIR / ".env")
    if not path.exists():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


load_dotenv()

# ------------------------------------------------------------------
# API設定（すべて無料枠のみ・自動課金禁止・ハード上限付き）
# ------------------------------------------------------------------
_ENV_SEC_UA = os.environ.get("SEC_USER_AGENT", "").strip()
SEC_USER_AGENT_IS_CUSTOM = bool(_ENV_SEC_UA)
SEC_USER_AGENT = _ENV_SEC_UA or "FundaLens ResearchApp research@fundalens.local"
FRED_API_KEY = os.environ.get("FRED_API_KEY", "").strip()
FINNHUB_API_KEY = os.environ.get("FINNHUB_API_KEY", "").strip()
FMP_API_KEY = os.environ.get("FMP_API_KEY", "").strip()
ALPHA_VANTAGE_API_KEY = os.environ.get("ALPHA_VANTAGE_API_KEY", "").strip()

# チャンク分割・分析上限（環境変数で制御可能）
YFINANCE_CHUNK_SIZE = max(50, min(100, int(os.environ.get("YFINANCE_CHUNK_SIZE", "50"))))
_MAX_DEEP_ENV = os.environ.get("MAX_DEEP_ANALYZE", "").strip()
MAX_DEEP_ANALYZE: Optional[int] = int(_MAX_DEEP_ENV) if _MAX_DEEP_ENV.isdigit() else None

# 無料枠を超えないための安全マージン付き日次・秒間ハード上限
# SEC EDGAR: 必ず0.15秒以上の待機（min_interval_sec >= 0.16s）を保証
API_QUOTA_LIMITS: Dict[str, Dict[str, float]] = {
    "sec": {"per_sec": 6.0, "min_interval_sec": 0.16, "daily_hard_cap": 100000},
    "fred": {"per_sec": 1.5, "min_interval_sec": 0.67, "daily_hard_cap": 10000},
    "yahoo": {"per_sec": 3.0, "min_interval_sec": 0.35, "daily_hard_cap": 15000},
    "finnhub": {"per_sec": 0.85, "min_interval_sec": 1.18, "daily_hard_cap": 3000},
    "fmp": {"per_sec": 1.0, "min_interval_sec": 1.0, "daily_hard_cap": 220},
    "alphavantage": {"per_sec": 0.08, "min_interval_sec": 12.5, "daily_hard_cap": 20},
}

# キャッシュ有効期限（差分更新用）
CACHE_TTL_DAYS = {
    "universe": 1,
    "sec_facts": 7,      # 新規ファイリング提出日が変わった場合は即再取得
    "yahoo_summary": 2,
    "macro": 1,
}

# ------------------------------------------------------------------
# GICS 11セクター（英語→日本語マッピング）
# ------------------------------------------------------------------
SECTOR_JA: Dict[str, str] = {
    "Technology": "情報技術",
    "Information Technology": "情報技術",
    "Healthcare": "ヘルスケア",
    "Health Care": "ヘルスケア",
    "Financial Services": "金融",
    "Financials": "金融",
    "Consumer Cyclical": "一般消費財",
    "Consumer Discretionary": "一般消費財",
    "Communication Services": "コミュニケーション",
    "Industrials": "資本財・サービス",
    "Consumer Defensive": "生活必需品",
    "Consumer Staples": "生活必需品",
    "Energy": "エネルギー",
    "Utilities": "公益事業",
    "Real Estate": "不動産",
    "Basic Materials": "素材",
    "Materials": "素材",
    "Unknown": "未分類",
}

CANONICAL_11_SECTORS: List[str] = [
    "情報技術",
    "ヘルスケア",
    "金融",
    "一般消費財",
    "コミュニケーション",
    "資本財・サービス",
    "生活必需品",
    "エネルギー",
    "公益事業",
    "不動産",
    "素材",
]


def normalize_sector_ja(raw_sector: Optional[str]) -> str:
    if not raw_sector:
        return "未分類"
    s = raw_sector.strip()
    if s in CANONICAL_11_SECTORS:
        return s
    return SECTOR_JA.get(s, SECTOR_JA.get(s.title(), "未分類"))


# ------------------------------------------------------------------
# 19業種別採点プロファイル判定（仕様書 Section 12）
# ------------------------------------------------------------------
# 各企業を以下の19業種＋標準のいずれかに分類し、採点基準・適正株価手法を最適化
INDUSTRY_PROFILES: Dict[str, Dict[str, object]] = {
    "半導体": {"ja": "半導体", "en_keywords": ["semiconductor"], "valuation": "PEG_PER", "high_growth": True},
    "AIインフラ": {"ja": "AIインフラ", "en_keywords": ["computer hardware", "server", "data center", "electronic components", "communication equipment", "information technology services"], "valuation": "EV_EBITDA_PEG", "high_growth": True},
    "SaaS": {"ja": "SaaS", "en_keywords": ["software - application", "cloud"], "valuation": "PSR_FCF", "high_growth": True},
    "ソフトウェア": {"ja": "ソフトウェア", "en_keywords": ["software - infrastructure", "software"], "valuation": "FCF_PEG", "high_growth": True},
    "サイバーセキュリティ": {"ja": "サイバーセキュリティ", "en_keywords": ["security", "cyber"], "valuation": "PSR_FCF", "high_growth": True},
    "宇宙": {"ja": "宇宙", "en_keywords": ["aerospace", "satellite", "space"], "valuation": "PSR_DCF", "high_growth": True},
    "量子コンピューター": {"ja": "量子コンピューター", "en_keywords": ["quantum"], "valuation": "PSR_RUNWAY", "high_growth": True},
    "ロボティクス": {"ja": "ロボティクス", "en_keywords": ["robot", "automation", "industrial machinery"], "valuation": "EV_EBITDA_PEG", "high_growth": True},
    "バイオ": {"ja": "バイオ", "en_keywords": ["biotechnology", "biotech"], "valuation": "PSR_RUNWAY", "high_growth": True},
    "製薬": {"ja": "製薬", "en_keywords": ["drug manufacturers", "pharmaceutical"], "valuation": "PER_DCF", "high_growth": False},
    "銀行": {"ja": "銀行", "en_keywords": ["banks -", "bank"], "valuation": "PBR_PER", "high_growth": False},
    "保険": {"ja": "保険", "en_keywords": ["insurance"], "valuation": "PBR_PER", "high_growth": False},
    "金融": {"ja": "金融", "en_keywords": ["capital markets", "credit services", "asset management", "financial", "fintech"], "valuation": "PER_PBR", "high_growth": False},
    "REIT": {"ja": "REIT", "en_keywords": ["reit"], "valuation": "FCF_YIELD", "high_growth": False},
    "原子力": {"ja": "原子力", "en_keywords": ["uranium", "nuclear"], "valuation": "EV_EBITDA", "high_growth": True},
    "電力": {"ja": "電力", "en_keywords": ["utilities", "electric", "independent power"], "valuation": "EV_EBITDA_PER", "high_growth": False},
    "エネルギー": {"ja": "エネルギー", "en_keywords": ["oil & gas", "energy", "solar", "renewable"], "valuation": "EV_EBITDA_FCF", "high_growth": False},
    "消費財": {"ja": "消費財", "en_keywords": ["retail", "consumer", "beverages", "packaged foods", "restaurants", "apparel", "household", "auto", "leisure", "internet retail"], "valuation": "PER_DCF", "high_growth": False},
    "資本財": {"ja": "資本財", "en_keywords": ["industrial", "engineering", "construction", "defense", "railroads", "freight", "farm & heavy", "electrical equipment", "building products"], "valuation": "EV_EBITDA_PER", "high_growth": False},
    "一般標準": {"ja": "一般標準", "en_keywords": [], "valuation": "DCF_PER", "high_growth": False},
}

# 専門テーマ銘柄の明示的ヒント（SEC/Yahoo業種名だけでは識別しにくい先端領域）
SPECIAL_INDUSTRY_TICKERS: Dict[str, str] = {
    # サイバーセキュリティ
    "CRWD": "サイバーセキュリティ", "PANW": "サイバーセキュリティ", "FTNT": "サイバーセキュリティ",
    "ZS": "サイバーセキュリティ", "S": "サイバーセキュリティ", "NET": "サイバーセキュリティ",
    "OKTA": "サイバーセキュリティ", "CYBR": "サイバーセキュリティ", "CHKP": "サイバーセキュリティ",
    # AIインフラ
    "ANET": "AIインフラ", "SMCI": "AIインフラ", "VRT": "AIインフラ", "DELL": "AIインフラ",
    "HPE": "AIインフラ", "EQIX": "AIインフラ", "DLR": "AIインフラ", "PLTR": "ソフトウェア",
    # 量子コンピューター
    "IONQ": "量子コンピューター", "RGTI": "量子コンピューター", "QBTS": "量子コンピューター", "QUBT": "量子コンピューター",
    # 宇宙
    "RKLB": "宇宙", "ASTS": "宇宙", "LUNR": "宇宙", "PL": "宇宙", "IRDM": "宇宙",
    # 原子力・電力AI
    "CEG": "原子力", "VST": "電力", "CCJ": "原子力", "SMR": "原子力", "OKLO": "原子力", "UEC": "原子力",
    # ロボティクス
    "ISRG": "ロボティクス", "SYM": "ロボティクス", "TER": "ロボティクス", "ROK": "ロボティクス", "PATH": "ロボティクス",
    # 半導体
    "NVDA": "半導体", "AMD": "半導体", "AVGO": "半導体", "TSM": "半導体", "ASML": "半導体",
    "INTC": "半導体", "QCOM": "半導体", "TXN": "半導体", "AMAT": "半導体", "LRCX": "半導体",
    "KLAC": "半導体", "MU": "半導体", "MRVL": "半導体", "ARM": "半導体", "ON": "半導体",
    "MPWR": "半導体", "NXPI": "半導体", "ADI": "半導体", "SNPS": "ソフトウェア", "CDNS": "ソフトウェア",
}


def classify_industry_profile(
    ticker: str,
    sector_en: Optional[str],
    industry_en: Optional[str],
    sic_desc: Optional[str] = None,
) -> str:
    """ティッカー・セクター・業種名・SIC記述から19業種プロファイルを決定する。"""
    t = (ticker or "").upper()
    if t in SPECIAL_INDUSTRY_TICKERS:
        return SPECIAL_INDUSTRY_TICKERS[t]

    blob = " ".join(filter(None, [industry_en, sic_desc, sector_en])).lower()
    if not blob:
        return "一般標準"

    priority_order = [
        "量子コンピューター", "サイバーセキュリティ", "半導体", "REIT", "原子力",
        "バイオ", "製薬", "銀行", "保険", "SaaS", "ソフトウェア", "AIインフラ",
        "宇宙", "ロボティクス", "電力", "エネルギー", "金融", "消費財", "資本財",
    ]
    for profile in priority_order:
        keywords = INDUSTRY_PROFILES[profile]["en_keywords"]
        if any(kw in blob for kw in keywords):
            return profile
    return "一般標準"


# ------------------------------------------------------------------
# 米国市場営業日・夏時間/冬時間判定（NYSE休場日カレンダー）
# Windows（tzdata未導入）でも完全動作する自前US/Eastern・JSTタイムゾーン対応
# ------------------------------------------------------------------
class _USEasternTZ(tzinfo):
    """米国東部時間 (EST=UTC-5 / EDT=UTC-4)。2007年以降の現行夏時間ルール準拠。"""

    @staticmethod
    def _is_dst(dt: Optional[datetime]) -> bool:
        if dt is None:
            return False
        y = dt.year
        # 3月第2日曜 02:00 開始
        mar1 = date(y, 3, 1)
        dst_start_day = 1 + ((6 - mar1.weekday()) % 7) + 7
        dst_start = datetime(y, 3, dst_start_day, 2, 0)
        # 11月第1日曜 02:00 終了
        nov1 = date(y, 11, 1)
        dst_end_day = 1 + ((6 - nov1.weekday()) % 7)
        dst_end = datetime(y, 11, dst_end_day, 2, 0)
        naive = dt.replace(tzinfo=None)
        return dst_start <= naive < dst_end

    def utcoffset(self, dt: Optional[datetime]) -> timedelta:
        return timedelta(hours=-4 if self._is_dst(dt) else -5)

    def dst(self, dt: Optional[datetime]) -> timedelta:
        return timedelta(hours=1 if self._is_dst(dt) else 0)

    def tzname(self, dt: Optional[datetime]) -> str:
        return "EDT" if self._is_dst(dt) else "EST"


def _load_tz(key: str, fallback: tzinfo) -> tzinfo:
    if ZoneInfo is None:
        return fallback
    try:
        return ZoneInfo(key)
    except ZoneInfoNotFoundError:
        return fallback


NY_TZ = _load_tz("America/New_York", _USEasternTZ())
JST_TZ = _load_tz("Asia/Tokyo", timezone(timedelta(hours=9), name="JST"))
UTC_TZ = timezone.utc


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    if month == 12:
        last = date(year, 12, 31)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _observed_holiday(d: date) -> date:
    if d.weekday() == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def _good_friday(year: int) -> date:
    # Anonymous Gregorian Easter algorithm
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    easter = date(year, month, day)
    return easter - timedelta(days=2)


def get_us_market_holidays(year: int) -> set[date]:
    """NYSE/NASDAQ の年間公式休場日セットを返す。"""
    holidays = {
        _observed_holiday(date(year, 1, 1)),          # New Year's Day
        _nth_weekday_of_month(year, 1, 0, 3),         # MLK Jr. Day
        _nth_weekday_of_month(year, 2, 0, 3),         # Presidents' Day
        _good_friday(year),                           # Good Friday
        _last_weekday_of_month(year, 5, 0),           # Memorial Day
        _observed_holiday(date(year, 6, 19)),         # Juneteenth
        _observed_holiday(date(year, 7, 4)),          # Independence Day
        _nth_weekday_of_month(year, 9, 0, 1),         # Labor Day
        _nth_weekday_of_month(year, 11, 3, 4),        # Thanksgiving Day
        _observed_holiday(date(year, 12, 25)),        # Christmas Day
    }
    return holidays


def is_us_trading_day(d: date) -> bool:
    if d.weekday() >= 5:
        return False
    return d not in get_us_market_holidays(d.year)


def latest_us_trading_date(now_utc: Optional[datetime] = None) -> date:
    """米国市場の最新営業日（引け後16:15 ET以降なら当日、引け前・休場日なら直前営業日）を返す。"""
    now = now_utc or datetime.now(UTC_TZ)
    ny_now = now.astimezone(NY_TZ)
    d = ny_now.date()
    # 米国通常取引終了(16:00 ET)＋データ確定バッファ(16:15 ET)より前は前営業日扱い
    if not is_us_trading_day(d) or ny_now.time() < time(16, 15):
        d -= timedelta(days=1)
        while not is_us_trading_day(d):
            d -= timedelta(days=1)
    return d


def should_run_scheduled_update(now_utc: Optional[datetime] = None) -> Tuple[bool, str]:
    """
    夏時間(EDT)・冬時間(EST)・米国休場日を自動判定し、
    「米国東部時間 (America/New_York) の営業日かつ 16:15 以降」であるかを判定する。
    """
    now = now_utc or datetime.now(UTC_TZ)
    ny_now = now.astimezone(NY_TZ)
    d = ny_now.date()
    dst_label = "夏時間(EDT)" if bool(ny_now.dst()) else "冬時間(EST)"

    if not is_us_trading_day(d):
        return False, f"{d} は米国市場休場日 ({dst_label}, NY時刻 {ny_now.strftime('%H:%M')})"
    if ny_now.time() < time(16, 15):
        return False, f"米国市場16:15 ETより前のためスキップ ({dst_label}, NY時刻 {ny_now.strftime('%H:%M')})"
    return True, f"米国市場営業日・16:15 ET以降 ({dst_label}, NY時刻 {ny_now.strftime('%H:%M')}, 対象営業日 {d})"
