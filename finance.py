"""
FundaLens 財務集計・業種別採点・適正株価・シナリオ・テンバガー・リスク・20ランキング生成モジュール (finance.py)

基本方針:
- ファンダメンタルズ 80点 + テクニカル 20点 = 合計 100点満点
- 欠損データの捏造禁止・欠損による過大評価防止（充足率と信頼度キャップ）
- 業種別（19業種＋標準）の採点基準＆適正株価手法切替
- 下向き50日移動平均線以下の銘柄には購入タイミング警告を明示
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import config


# ------------------------------------------------------------------
# 数値ユーティリティ
# ------------------------------------------------------------------
def _safe_float(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _safe_div(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or b == 0:
        return None
    return a / b


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _linear_score(
    val: Optional[float], low: float, high: float, max_pts: float, invert: bool = False
) -> Optional[float]:
    if val is None:
        return None
    if high == low:
        return max_pts * 0.5
    if invert:
        ratio = (high - val) / (high - low)
    else:
        ratio = (val - low) / (high - low)
    return round(_clamp(ratio, 0.0, 1.0) * max_pts, 2)


def _cagr(latest: Optional[float], past: Optional[float], years: int) -> Optional[float]:
    if latest is None or past is None or years <= 0:
        return None
    if latest <= 0 or past <= 0:
        return None
    try:
        return (latest / past) ** (1.0 / years) - 1.0
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def _round_opt(v: Optional[float], digits: int = 2) -> Optional[float]:
    if v is None:
        return None
    return round(v, digits)


def _grade_from_score(score: float) -> str:
    if score >= 95:
        return "SS"
    if score >= 90:
        return "S"
    if score >= 80:
        return "A"
    if score >= 70:
        return "B"
    if score >= 60:
        return "C"
    return "D"


# ------------------------------------------------------------------
# 1. SEC + Yahoo 財務指標の統合計算
# ------------------------------------------------------------------
def _series_vals(sec_parsed: Dict[str, Any], freq: str, key: str) -> List[Dict[str, Any]]:
    return sec_parsed.get(freq, {}).get(key, []) or []


def _latest_val(sec_parsed: Dict[str, Any], freq: str, key: str, idx: int = 0) -> Optional[float]:
    arr = _series_vals(sec_parsed, freq, key)
    if idx < len(arr):
        return _safe_float(arr[idx].get("val"))
    return None


def _consecutive_growth_count(series: List[Dict[str, Any]]) -> int:
    """日付降順リストで直近から何期連続で前期比プラス成長しているかを数える。"""
    if len(series) < 2:
        return 0
    count = 0
    for i in range(len(series) - 1):
        curr = _safe_float(series[i].get("val"))
        prev = _safe_float(series[i + 1].get("val"))
        if curr is None or prev is None or prev <= 0:
            break
        if curr > prev:
            count += 1
        else:
            break
    return count


def _quarterly_yoy(q_series: List[Dict[str, Any]]) -> Tuple[Optional[float], Optional[float]]:
    """
    単体四半期時系列から直近四半期YoYと1四半期前YoYを計算（成長加速/減速判定用）。
    日付が約1年（300〜430日）離れた四半期を照合する。
    """
    if len(q_series) < 5:
        return None, None

    def find_yoy_at(idx: int) -> Optional[float]:
        if idx >= len(q_series):
            return None
        c = q_series[idx]
        c_val = _safe_float(c.get("val"))
        if c_val is None:
            return None
        try:
            d_curr = datetime.strptime(c["end"][:10], "%Y-%m-%d")
        except ValueError:
            return None
        for j in range(idx + 1, len(q_series)):
            p = q_series[j]
            try:
                d_prev = datetime.strptime(p["end"][:10], "%Y-%m-%d")
            except ValueError:
                continue
            diff = (d_curr - d_prev).days
            if 310 <= diff <= 420:
                p_val = _safe_float(p.get("val"))
                if p_val is not None and p_val > 0:
                    return (c_val - p_val) / p_val
        return None

    return find_yoy_at(0), find_yoy_at(1)


def compute_financial_metrics(
    ticker_info: Dict[str, Any],
    sec_cache: Optional[Dict[str, Any]],
    yahoo_cache: Optional[Dict[str, Any]],
    price_cache: Optional[Dict[str, Any]],
    macro: Dict[str, Dict[str, Any]],
    finnhub_earnings: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """SEC EDGAR(主) + Yahoo Finance(補完) + FRED(無リスク金利) から全指標を算出する。"""
    sec = (sec_cache or {}).get("parsed") or {}
    yf = (yahoo_cache or {}).get("summary") or {}
    bars = (price_cache or {}).get("bars") or []

    sources_used: List[Dict[str, str]] = []
    if sec_cache and sec.get("annual"):
        sources_used.append(
            {
                "name": "SEC EDGAR XBRL (10-K/10-Q)",
                "updated_at": sec_cache.get("fetched_at") or "",
                "detail": f"最新提出: {sec_cache.get('latest_form') or '-'} ({sec_cache.get('latest_filing_date') or '-'})",
            }
        )
    if yahoo_cache and yf:
        sources_used.append(
            {
                "name": "Yahoo Finance (市場・決算予想・業種)",
                "updated_at": yahoo_cache.get("fetched_at") or "",
                "detail": "株価指標・コンセンサス予想・決算サプライズ",
            }
        )
    if price_cache and bars:
        sources_used.append(
            {
                "name": "Yahoo Finance Chart (日足株価・出来高)",
                "updated_at": price_cache.get("fetched_at") or "",
                "detail": f"最新日足: {price_cache.get('last_bar_date') or '-'} ({len(bars)}営業日)",
            }
        )
    if macro.get("DGS10"):
        sources_used.append(
            {
                "name": f"FRED ({macro['DGS10'].get('source', 'FRED')})",
                "updated_at": macro["DGS10"].get("obs_date") or "",
                "detail": f"米国10年債利回り: {macro['DGS10'].get('value')}%",
            }
        )
    if finnhub_earnings:
        sources_used.append(
            {
                "name": "Finnhub (決算サプライズ補完)",
                "updated_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "detail": f"最大{len(finnhub_earnings)}四半期",
            }
        )

    # 基本株価・時価総額
    current_price = (
        bars[-1]["close"] if bars else _safe_float(yf.get("current_price"))
    )
    shares_sec = _latest_val(sec, "quarterly", "shares", 0) or _latest_val(sec, "annual", "shares", 0)
    shares_out = _safe_float(yf.get("shares_outstanding")) or shares_sec
    market_cap = _safe_float(yf.get("market_cap"))
    if market_cap is None and current_price and shares_out:
        market_cap = current_price * shares_out

    # 業種・セクター
    sector_en = yf.get("sector_en") or ticker_info.get("sector_en")
    industry_en = yf.get("industry_en") or ticker_info.get("industry_en")
    sic_desc = (sec_cache or {}).get("sic_desc")
    sector_ja = config.normalize_sector_ja(sector_en)
    industry_profile = config.classify_industry_profile(
        ticker_info["ticker"], sector_en, industry_en, sic_desc
    )

    # 売上高シリーズ
    rev_ann = _series_vals(sec, "annual", "revenue")
    rev_qtr = _series_vals(sec, "quarterly", "revenue")
    rev_0 = _latest_val(sec, "annual", "revenue", 0)
    rev_1 = _latest_val(sec, "annual", "revenue", 1)
    rev_3 = _latest_val(sec, "annual", "revenue", 3)
    rev_5 = _latest_val(sec, "annual", "revenue", 5)

    rev_yoy_ann = _safe_div(rev_0 - rev_1, abs(rev_1)) if (rev_0 is not None and rev_1 and rev_1 > 0) else None
    rev_q_yoy, rev_q_prev_yoy = _quarterly_yoy(rev_qtr)
    if rev_q_yoy is None:
        rev_q_yoy = _safe_float(yf.get("revenue_growth_yf"))
    rev_cagr_3y = _cagr(rev_0, rev_3, 3)
    rev_cagr_5y = _cagr(rev_0, rev_5, 5)
    rev_accel = (
        (rev_q_yoy - rev_q_prev_yoy)
        if (rev_q_yoy is not None and rev_q_prev_yoy is not None)
        else (
            (rev_yoy_ann - _safe_div(rev_1 - _latest_val(sec, "annual", "revenue", 2), _latest_val(sec, "annual", "revenue", 2)))
            if (rev_yoy_ann is not None and rev_1 and _latest_val(sec, "annual", "revenue", 2) and _latest_val(sec, "annual", "revenue", 2) > 0)
            else None
        )
    )
    consecutive_rev_years = _consecutive_growth_count(rev_ann)

    # 利益シリーズ（営業利益・純利益・EPS）
    op_0 = _latest_val(sec, "annual", "operating_income", 0)
    op_1 = _latest_val(sec, "annual", "operating_income", 1)
    ni_ann = _series_vals(sec, "annual", "net_income")
    ni_0 = _latest_val(sec, "annual", "net_income", 0)
    ni_1 = _latest_val(sec, "annual", "net_income", 1)
    ni_q_0 = _latest_val(sec, "quarterly", "net_income", 0)
    ni_q_1 = _latest_val(sec, "quarterly", "net_income", 1)
    eps_0 = _latest_val(sec, "annual", "eps_diluted", 0)
    eps_1 = _latest_val(sec, "annual", "eps_diluted", 1)
    eps_3 = _latest_val(sec, "annual", "eps_diluted", 3)

    op_growth = _safe_div(op_0 - op_1, abs(op_1)) if (op_0 is not None and op_1 and op_1 > 0) else None
    ni_growth = _safe_div(ni_0 - ni_1, abs(ni_1)) if (ni_0 is not None and ni_1 and ni_1 > 0) else None
    eps_growth = _safe_div(eps_0 - eps_1, abs(eps_1)) if (eps_0 is not None and eps_1 and eps_1 > 0) else _safe_float(yf.get("earnings_growth_yf"))
    eps_cagr_3y = _cagr(eps_0, eps_3, 3)
    consecutive_ni_years = _consecutive_growth_count(ni_ann)

    # 黒字転換判定（通期または直近四半期で赤字→黒字）
    turned_profitable = False
    if ni_0 is not None and ni_1 is not None and ni_1 < 0 and ni_0 > 0:
        turned_profitable = True
    elif op_0 is not None and op_1 is not None and op_1 < 0 and op_0 > 0:
        turned_profitable = True
    elif ni_q_0 is not None and ni_q_1 is not None and ni_q_1 < 0 and ni_q_0 > 0:
        turned_profitable = True

    # 粗利益率・営業利益率・純利益率・利益率改善・営業レバレッジ
    gp_0 = _latest_val(sec, "annual", "gross_profit", 0)
    gp_1 = _latest_val(sec, "annual", "gross_profit", 1)
    gross_margin = _safe_div(gp_0, rev_0) if (gp_0 is not None and rev_0 and rev_0 > 0) else _safe_float(yf.get("gross_margins_yf"))
    gross_margin_prev = _safe_div(gp_1, rev_1) if (gp_1 is not None and rev_1 and rev_1 > 0) else None

    op_margin = _safe_div(op_0, rev_0) if (op_0 is not None and rev_0 and rev_0 > 0) else _safe_float(yf.get("operating_margins_yf"))
    op_margin_prev = _safe_div(op_1, rev_1) if (op_1 is not None and rev_1 and rev_1 > 0) else None
    margin_improvement = (
        (op_margin - op_margin_prev)
        if (op_margin is not None and op_margin_prev is not None)
        else ((gross_margin - gross_margin_prev) if (gross_margin is not None and gross_margin_prev is not None) else None)
    )
    net_margin = _safe_div(ni_0, rev_0) if (ni_0 is not None and rev_0 and rev_0 > 0) else _safe_float(yf.get("profit_margins_yf"))

    # 営業レバレッジ = 営業利益成長率 / 売上成長率（双方プラスまたは売上増時）
    operating_leverage = None
    if op_growth is not None and rev_yoy_ann is not None and rev_yoy_ann > 0.02:
        operating_leverage = _clamp(op_growth / rev_yoy_ann, -5.0, 10.0)

    # 貸借対照表項目（最新四半期優先、なければ年次）
    def bs_val(key: str, idx: int = 0) -> Optional[float]:
        v = _latest_val(sec, "quarterly", key, idx)
        if v is None:
            v = _latest_val(sec, "annual", key, idx)
        return v

    total_assets = bs_val("total_assets", 0)
    total_assets_prev = _latest_val(sec, "annual", "total_assets", 1)
    current_assets = bs_val("current_assets", 0)
    current_assets_prev = _latest_val(sec, "annual", "current_assets", 1)
    current_liabilities = bs_val("current_liabilities", 0)
    current_liabilities_prev = _latest_val(sec, "annual", "current_liabilities", 1)
    total_liabilities = bs_val("total_liabilities", 0)
    equity = bs_val("equity", 0)
    retained_earnings = bs_val("retained_earnings", 0)
    cash_sec = bs_val("cash", 0)
    st_inv = bs_val("short_term_investments", 0) or 0.0
    total_cash = (cash_sec + st_inv) if cash_sec is not None else _safe_float(yf.get("total_cash_yf"))

    lt_debt = bs_val("long_term_debt", 0)
    lt_debt_prev = _latest_val(sec, "annual", "long_term_debt", 1)
    st_debt = bs_val("short_term_debt", 0) or 0.0
    total_debt = (lt_debt + st_debt) if lt_debt is not None else _safe_float(yf.get("total_debt_yf"))
    if total_debt is None and st_debt > 0:
        total_debt = st_debt

    if total_liabilities is None and total_assets is not None and equity is not None:
        total_liabilities = max(0.0, total_assets - equity)

    equity_ratio = _safe_div(equity, total_assets) if (equity is not None and total_assets and total_assets > 0) else None
    current_ratio = _safe_div(current_assets, current_liabilities) if (current_assets is not None and current_liabilities and current_liabilities > 0) else _safe_float(yf.get("current_ratio_yf"))
    net_cash = (total_cash - total_debt) if (total_cash is not None and total_debt is not None) else None
    net_cash_to_mcap = _safe_div(net_cash, market_cap) if (net_cash is not None and market_cap and market_cap > 0) else None

    # 収益性: ROE / ROA / ROIC / WACC
    roe = _safe_div(ni_0, equity) if (ni_0 is not None and equity and equity > 0) else _safe_float(yf.get("roe_yf"))
    roa = _safe_div(ni_0, total_assets) if (ni_0 is not None and total_assets and total_assets > 0) else _safe_float(yf.get("roa_yf"))
    roic = None
    if op_0 is not None and equity is not None and total_debt is not None:
        invested_capital = equity + total_debt - (total_cash or 0.0)
        if invested_capital > 0:
            nopat = op_0 * (1.0 - 0.21)  # 米国連邦法定実効税率ベース
            roic = nopat / invested_capital

    # WACC（FRED/実測の米国10年債利回りと実測ベータ値のみ使用。欠損時は仮置きせず評価保留）
    rf_raw = _safe_float((macro.get("DGS10") or {}).get("value"))
    rf = (rf_raw / 100.0) if rf_raw is not None else None
    beta = _safe_float(yf.get("beta"))
    wacc: Optional[float] = None
    if rf is not None and beta is not None:
        beta_clamped = _clamp(beta, 0.3, 2.5)
        erp = 0.05  # 株式リスクプレミアム（CAPM標準パラメータ）
        cost_of_equity = rf + beta_clamped * erp
        cost_of_debt_after_tax = (rf + 0.018) * (1.0 - 0.21)
        if market_cap and market_cap > 0 and total_debt is not None and total_debt >= 0:
            v_tot = market_cap + total_debt
            wacc = (market_cap / v_tot) * cost_of_equity + (total_debt / v_tot) * cost_of_debt_after_tax
        else:
            wacc = cost_of_equity
        wacc = _clamp(wacc, 0.05, 0.16)
    roic_minus_wacc = (roic - wacc) if (roic is not None and wacc is not None) else None

    # キャッシュフロー & 希薄化
    ocf_0 = _latest_val(sec, "annual", "operating_cf", 0)
    ocf_1 = _latest_val(sec, "annual", "operating_cf", 1)
    capex_0 = _latest_val(sec, "annual", "capex", 0)
    capex_1 = _latest_val(sec, "annual", "capex", 1)
    fcf_0 = (ocf_0 - abs(capex_0)) if (ocf_0 is not None and capex_0 is not None) else _safe_float(yf.get("free_cashflow_yf"))
    fcf_1 = (ocf_1 - abs(capex_1)) if (ocf_1 is not None and capex_1 is not None) else None
    if ocf_0 is None:
        ocf_0 = _safe_float(yf.get("operating_cashflow_yf"))

    fcf_growth = _safe_div(fcf_0 - fcf_1, abs(fcf_1)) if (fcf_0 is not None and fcf_1 and fcf_1 > 0) else None
    fcf_margin = _safe_div(fcf_0, rev_0) if (fcf_0 is not None and rev_0 and rev_0 > 0) else None
    ocf_to_ni = _safe_div(ocf_0, ni_0) if (ocf_0 is not None and ni_0 and ni_0 > 0) else None

    sbc_0 = _latest_val(sec, "annual", "sbc", 0)
    sbc_to_rev = _safe_div(sbc_0, rev_0) if (sbc_0 is not None and rev_0 and rev_0 > 0) else None
    rd_0 = _latest_val(sec, "annual", "rd_expense", 0)
    rd_to_rev = _safe_div(rd_0, rev_0) if (rd_0 is not None and rev_0 and rev_0 > 0) else None

    # 株式希薄化率（年次発行済株式数の前年比変化）
    sh_ann_0 = _latest_val(sec, "annual", "shares", 0)
    sh_ann_1 = _latest_val(sec, "annual", "shares", 1)
    dilution_rate = _safe_div(sh_ann_0 - sh_ann_1, sh_ann_1) if (sh_ann_0 and sh_ann_1 and sh_ann_1 > 0) else None

    # 負債返済能力（純有利子負債 / 営業CF または EBITDA）
    dep_0 = _latest_val(sec, "annual", "depreciation", 0) or 0.0
    ebitda = (op_0 + abs(dep_0)) if (op_0 is not None and dep_0 is not None) else _safe_float(yf.get("ebitda_yf"))
    net_debt = (total_debt - total_cash) if (total_debt is not None and total_cash is not None) else None
    net_debt_to_ebitda = None
    if net_debt is not None and ebitda and ebitda > 0:
        net_debt_to_ebitda = net_debt / ebitda

    # バリュエーション倍率
    trailing_pe = _safe_float(yf.get("trailing_pe"))
    if trailing_pe is None and current_price and eps_0 and eps_0 > 0:
        trailing_pe = current_price / eps_0
    forward_pe = _safe_float(yf.get("forward_pe"))
    peg = _safe_float(yf.get("peg_ratio"))
    if peg is None and forward_pe and eps_growth and eps_growth > 0.03:
        peg = forward_pe / (eps_growth * 100.0)
    pbr = _safe_float(yf.get("price_to_book"))
    if pbr is None and market_cap and equity and equity > 0:
        pbr = market_cap / equity
    psr = _safe_float(yf.get("price_to_sales"))
    if psr is None and market_cap and rev_0 and rev_0 > 0:
        psr = market_cap / rev_0
    ev = _safe_float(yf.get("enterprise_value"))
    if ev is None and market_cap is not None and net_debt is not None:
        ev = market_cap + net_debt
    ev_ebitda = _safe_float(yf.get("ev_to_ebitda"))
    if ev_ebitda is None and ev and ebitda and ebitda > 0:
        ev_ebitda = ev / ebitda
    fcf_yield = _safe_div(fcf_0, market_cap) if (fcf_0 is not None and market_cap and market_cap > 0) else None

    # 粗利益率の長期安定性（競争優位性の定量プロキシ）
    gm_history = []
    gp_ann = _series_vals(sec, "annual", "gross_profit")
    if gp_ann and rev_ann:
        rmap = {x["end"][:7]: x["val"] for x in rev_ann if x.get("val")}
        for g in gp_ann[:5]:
            rv = rmap.get(g["end"][:7])
            if rv and rv > 0:
                gm_history.append(g["val"] / rv)
    gm_stability_std = statistics.stdev(gm_history) if len(gm_history) >= 3 else None

    # 決算サプライズ & 業績予想修正（セクション8）
    earnings_history = finnhub_earnings if (finnhub_earnings and len(finnhub_earnings) > len(yf.get("earnings_history") or [])) else (yf.get("earnings_history") or [])
    # 最新四半期から連続予想超過回数
    beat_streak = 0
    latest_surprise_pct = None
    for idx_e, eh in enumerate(reversed(earnings_history) if not finnhub_earnings else earnings_history):
        sp = _safe_float(eh.get("surprise_pct"))
        if idx_e == 0:
            latest_surprise_pct = sp
        if sp is not None and sp > 0:
            beat_streak += 1
        else:
            break

    # 業績予想修正（30日・90日でのEPSコンセンサス変化率）
    trends = yf.get("earnings_trend") or []
    eps_rev_30d_pct = None
    eps_rev_90d_pct = None
    fwd_rev_growth = None
    fwd_eps_growth = None
    up_revisions_30d = 0
    down_revisions_30d = 0
    for tr in trends:
        if tr.get("period") in ("0y", "+1y"):
            cur_e = _safe_float(tr.get("eps_current"))
            e30 = _safe_float(tr.get("eps_30d_ago"))
            e90 = _safe_float(tr.get("eps_90d_ago"))
            if tr.get("period") == "0y":
                if cur_e is not None and e30 and abs(e30) > 0.05:
                    eps_rev_30d_pct = (cur_e - e30) / abs(e30)
                if cur_e is not None and e90 and abs(e90) > 0.05:
                    eps_rev_90d_pct = (cur_e - e90) / abs(e90)
                fwd_rev_growth = _safe_float(tr.get("rev_growth"))
                fwd_eps_growth = _safe_float(tr.get("growth"))
            up_revisions_30d += int(_safe_float(tr.get("up_last_30d")) or 0)
            down_revisions_30d += int(_safe_float(tr.get("down_last_30d")) or 0)

    # 決算後の株価反応（最新10-Q/10-K提出日付近の±3営業日リターン）
    post_earnings_reaction = None
    filing_date = (sec_cache or {}).get("latest_filing_date")
    if filing_date and bars:
        for bi, b in enumerate(bars):
            if b["date"] >= filing_date:
                prev_idx = max(0, bi - 2)
                after_idx = min(len(bars) - 1, bi + 2)
                if bars[prev_idx]["close"] > 0:
                    post_earnings_reaction = (bars[after_idx]["close"] - bars[prev_idx]["close"]) / bars[prev_idx]["close"]
                break

    # 売掛金・棚卸資産の異常増加チェック用
    ar_0 = _latest_val(sec, "annual", "receivables", 0)
    ar_1 = _latest_val(sec, "annual", "receivables", 1)
    inv_0 = _latest_val(sec, "annual", "inventory", 0)
    inv_1 = _latest_val(sec, "annual", "inventory", 1)
    ar_growth = _safe_div(ar_0 - ar_1, ar_1) if (ar_0 is not None and ar_1 and ar_1 > 0) else None
    inv_growth = _safe_div(inv_0 - inv_1, inv_1) if (inv_0 is not None and inv_1 and inv_1 > 0) else None

    # 赤字成長企業フラグ
    is_unprofitable_growth = (
        ((ni_0 is not None and ni_0 <= 0) or (op_0 is not None and op_0 <= 0))
        and ((rev_q_yoy is not None and rev_q_yoy >= 0.15) or (rev_yoy_ann is not None and rev_yoy_ann >= 0.15))
    )

    return {
        "profile": {
            "ticker": ticker_info["ticker"],
            "name": ticker_info.get("name") or sec.get("entity_name") or ticker_info["ticker"],
            "exchange": ticker_info.get("exchange") or (price_cache or {}).get("meta", {}).get("exchangeName") or "US",
            "country": yf.get("country") or "United States",
            "is_adr": bool(yf.get("country") and yf.get("country") != "United States"),
            "is_sp500": bool(ticker_info.get("is_sp500")),
            "is_ndx100": bool(ticker_info.get("is_ndx100")),
            "is_index_member": bool(ticker_info.get("is_sp500") or ticker_info.get("is_ndx100")),
            "sector_en": sector_en or "Unknown",
            "sector_ja": sector_ja,
            "industry_en": industry_en or sic_desc or "Unknown",
            "industry_profile": industry_profile,
            "market_cap": market_cap,
            "cap_tier": (
                "大型株" if (market_cap and market_cap >= 10e9)
                else ("中型株" if (market_cap and market_cap >= 2e9) else ("小型株" if market_cap else "不明"))
            ),
            "employees": yf.get("employees"),
            "website": yf.get("website"),
            "is_unprofitable_growth": is_unprofitable_growth,
        },
        "metrics": {
            "revenue": rev_0,
            "revenue_prev": rev_1,
            "revenue_yoy_ann": rev_yoy_ann,
            "revenue_q_yoy": rev_q_yoy,
            "revenue_cagr_3y": rev_cagr_3y,
            "revenue_cagr_5y": rev_cagr_5y,
            "revenue_accel": rev_accel,
            "consecutive_rev_years": consecutive_rev_years,
            "operating_income": op_0,
            "operating_income_prev": op_1,
            "op_growth": op_growth,
            "net_income": ni_0,
            "net_income_prev": ni_1,
            "ni_growth": ni_growth,
            "consecutive_ni_years": consecutive_ni_years,
            "eps_diluted": eps_0 or _safe_float(yf.get("trailing_eps")),
            "forward_eps": _safe_float(yf.get("forward_eps")),
            "eps_growth": eps_growth,
            "eps_cagr_3y": eps_cagr_3y,
            "turned_profitable": turned_profitable,
            "gross_margin": gross_margin,
            "gross_margin_prev": gross_margin_prev,
            "gm_stability_std": gm_stability_std,
            "op_margin": op_margin,
            "op_margin_prev": op_margin_prev,
            "margin_improvement": margin_improvement,
            "net_margin": net_margin,
            "operating_leverage": operating_leverage,
            "roe": roe,
            "roa": roa,
            "roic": roic,
            "wacc": wacc,
            "roic_minus_wacc": roic_minus_wacc,
            "risk_free_rate": rf,
            "beta": beta,
            "total_assets": total_assets,
            "total_assets_prev": total_assets_prev,
            "current_assets": current_assets,
            "current_assets_prev": current_assets_prev,
            "current_liabilities": current_liabilities,
            "current_liabilities_prev": current_liabilities_prev,
            "total_liabilities": total_liabilities,
            "total_liabilities_prev": _latest_val(sec, "annual", "total_liabilities", 1),
            "equity": equity,
            "retained_earnings": retained_earnings,
            "total_cash": total_cash,
            "total_debt": total_debt,
            "lt_debt": lt_debt,
            "lt_debt_prev": lt_debt_prev,
            "net_cash": net_cash,
            "net_cash_to_mcap": net_cash_to_mcap,
            "equity_ratio": equity_ratio,
            "current_ratio": current_ratio,
            "ebitda": ebitda,
            "net_debt_to_ebitda": net_debt_to_ebitda,
            "operating_cf": ocf_0,
            "operating_cf_prev": ocf_1,
            "fcf": fcf_0,
            "fcf_prev": fcf_1,
            "fcf_growth": fcf_growth,
            "fcf_margin": fcf_margin,
            "ocf_to_ni": ocf_to_ni,
            "sbc": sbc_0,
            "sbc_to_rev": sbc_to_rev,
            "rd_expense": rd_0,
            "rd_to_rev": rd_to_rev,
            "shares_outstanding": shares_out,
            "dilution_rate": dilution_rate,
            "trailing_pe": trailing_pe,
            "forward_pe": forward_pe,
            "peg": peg,
            "pbr": pbr,
            "psr": psr,
            "ev": ev,
            "ev_ebitda": ev_ebitda,
            "fcf_yield": fcf_yield,
            "dividend_yield": _safe_float(yf.get("dividend_yield")),
            "held_percent_insiders": _safe_float(yf.get("held_percent_insiders")),
            "held_percent_institutions": _safe_float(yf.get("held_percent_institutions")),
            "short_percent_float": _safe_float(yf.get("short_percent_float")),
            "target_mean_price": _safe_float(yf.get("target_mean_price")),
            "analyst_count": _safe_float(yf.get("analyst_count")),
            "recommendation_key": yf.get("recommendation_key"),
            "ar_0": ar_0,
            "ar_1": ar_1,
            "ar_growth": ar_growth,
            "inv_0": inv_0,
            "inv_1": inv_1,
            "inv_growth": inv_growth,
            "ppe_0": _latest_val(sec, "annual", "ppe_net", 0),
            "ppe_1": _latest_val(sec, "annual", "ppe_net", 1),
            "dep_0": dep_0,
            "dep_1": _latest_val(sec, "annual", "depreciation", 1),
            "sga_0": _latest_val(sec, "annual", "sga_expense", 0),
            "sga_1": _latest_val(sec, "annual", "sga_expense", 1),
            "insider_form4_count_90d": sec.get("insider_form4_count_90d"),
            "insider_transactions": yf.get("insider_transactions") or [],
        },
        "earnings": {
            "history": earnings_history[-8:],
            "latest_surprise_pct": latest_surprise_pct,
            "beat_streak": beat_streak,
            "eps_rev_30d_pct": eps_rev_30d_pct,
            "eps_rev_90d_pct": eps_rev_90d_pct,
            "up_revisions_30d": up_revisions_30d,
            "down_revisions_30d": down_revisions_30d,
            "fwd_rev_growth": fwd_rev_growth,
            "fwd_eps_growth": fwd_eps_growth,
            "next_earnings_dates": yf.get("next_earnings_dates") or [],
            "post_earnings_reaction": post_earnings_reaction,
            "latest_filing_date": filing_date,
        },
        "annual_series": {
            "revenue": [{"end": x["end"], "val": x["val"]} for x in rev_ann[:5]][::-1],
            "net_income": [{"end": x["end"], "val": x["val"]} for x in ni_ann[:5]][::-1],
            "operating_cf": [{"end": x["end"], "val": x["val"]} for x in _series_vals(sec, "annual", "operating_cf")[:5]][::-1],
        },
        "sources": sources_used,
    }


# ------------------------------------------------------------------
# 2. テクニカル分析（20点満点）＋購入タイミング警告
# ------------------------------------------------------------------
def score_technicals(
    price_cache: Optional[Dict[str, Any]],
    spy_bars: Optional[List[Dict[str, Any]]],
) -> Dict[str, Any]:
    """
    テクニカル 20点満点:
    - 50日移動平均線: 8点
    - 200日移動平均線: 4点
    - 相対強度(RS): 4点
    - 出来高・高値更新: 4点
    下向き50日線より下に株価がある場合は購入タイミング警告を強制表示。
    """
    bars = (price_cache or {}).get("bars") or []
    meta = (price_cache or {}).get("meta") or {}
    if len(bars) < 20:
        return {
            "score": 0.0,
            "max_score": 20.0,
            "breakdown": {"sma50": 0.0, "sma200": 0.0, "rs": 0.0, "volume_high": 0.0},
            "timing_status": "データ不足",
            "timing_warning": True,
            "timing_warning_reason": "株価履歴が20営業日未満のためテクニカル判定不可",
            "price": {"current": bars[-1]["close"] if bars else None},
            "indicators": {},
            "available_submetrics": 0,
            "total_submetrics": 4,
            "reasons": ["日足データ不足のためテクニカル評価保留"],
        }

    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    vols = [b["volume"] for b in bars]
    curr = closes[-1]
    prev_close = closes[-2] if len(closes) >= 2 else curr
    day_change_pct = _safe_div(curr - prev_close, prev_close)

    # 50日・200日移動平均
    sma50 = statistics.mean(closes[-50:]) if len(closes) >= 50 else statistics.mean(closes)
    sma50_10d_ago = statistics.mean(closes[-60:-10]) if len(closes) >= 60 else None
    sma50_rising = bool(sma50_10d_ago is not None and sma50 > sma50_10d_ago)
    above_sma50 = curr > sma50
    dist_sma50 = _safe_div(curr - sma50, sma50)

    sma200 = statistics.mean(closes[-200:]) if len(closes) >= 200 else None
    above_sma200 = bool(sma200 is not None and curr > sma200)
    golden_cross = bool(sma200 is not None and sma50 > sma200)
    dist_sma200 = _safe_div(curr - sma200, sma200) if sma200 else None

    # 1) 50日移動平均線 (8点)
    pts_50 = 0.0
    reasons: List[str] = []
    if above_sma50:
        pts_50 += 4.5
        reasons.append(f"株価は50日線({sma50:.2f})を上回る(+{(dist_sma50 or 0)*100:.1f}%)")
    else:
        reasons.append(f"株価は50日線({sma50:.2f})を下回る({(dist_sma50 or 0)*100:.1f}%)")
    if sma50_rising:
        pts_50 += 3.5
        reasons.append("50日移動平均線が上向き基調")
    else:
        reasons.append("50日移動平均線が下向き・横ばい")
    # 過熱（50日線から+35%超乖離）の軽微調整
    if dist_sma50 is not None and dist_sma50 > 0.35:
        pts_50 = max(4.0, pts_50 - 1.0)
    pts_50 = round(_clamp(pts_50, 0.0, 8.0), 2)

    # 2) 200日移動平均線 (4点)
    pts_200 = 0.0
    avail_sub = 2  # sma50 + volume_high
    if sma200 is not None:
        avail_sub += 1
        if above_sma200:
            pts_200 += 2.5
        if golden_cross:
            pts_200 += 1.5
            reasons.append("50日線が200日線を上回る上昇配列")
    pts_200 = round(_clamp(pts_200, 0.0, 4.0), 2)

    # 3) 相対強度 RS (4点): 対SPYの3M / 6M / 12M アウトパフォーム
    def ret_n(series_bars: List[Dict[str, Any]], n: int) -> Optional[float]:
        if len(series_bars) <= n:
            return None
        p0 = series_bars[-n - 1]["close"]
        p1 = series_bars[-1]["close"]
        return _safe_div(p1 - p0, p0)

    r3m = ret_n(bars, 63)
    r6m = ret_n(bars, 126)
    r12m = ret_n(bars, 252)
    rs_excess_weighted = None
    pts_rs = 0.0
    if spy_bars and len(spy_bars) >= 65:
        spy_3m = ret_n(spy_bars, 63)
        spy_6m = ret_n(spy_bars, 126)
        spy_12m = ret_n(spy_bars, 252)
        comps = []
        if r3m is not None and spy_3m is not None:
            comps.append((r3m - spy_3m, 0.4))
        if r6m is not None and spy_6m is not None:
            comps.append((r6m - spy_6m, 0.35))
        if r12m is not None and spy_12m is not None:
            comps.append((r12m - spy_12m, 0.25))
        if comps:
            avail_sub += 1
            wsum = sum(w for _, w in comps)
            rs_excess_weighted = sum(v * w for v, w in comps) / wsum
            pts_rs = _linear_score(rs_excess_weighted, -0.15, 0.30, 4.0) or 0.0
            if rs_excess_weighted > 0.05:
                reasons.append(f"対S&P500相対強度が良好(+{rs_excess_weighted*100:.1f}%)")

    # 4) 出来高・高値更新 (4点)
    w52_high = _safe_float(meta.get("fiftyTwoWeekHigh")) or max(highs[-252:])
    w52_low = _safe_float(meta.get("fiftyTwoWeekLow")) or min(b["low"] for b in bars[-252:])
    ath = _safe_float(meta.get("allTimeHigh"))
    pct_from_52w_high = _safe_div(curr - w52_high, w52_high) if w52_high else None
    is_52w_high_breakout = bool(w52_high and curr >= w52_high * 0.98)
    is_ath_breakout = bool(ath and curr >= ath * 0.98)

    avg_vol_20 = statistics.mean(vols[-21:-1]) if len(vols) >= 21 else (statistics.mean(vols) if vols else 0)
    last_vol = vols[-1] if vols else 0
    vol_ratio = _safe_div(last_vol, avg_vol_20) if avg_vol_20 > 0 else None
    is_vol_surge = bool(vol_ratio is not None and vol_ratio >= 1.6 and (day_change_pct or 0) > 0)

    pts_vh = 0.0
    if pct_from_52w_high is not None:
        # 52週高値から-20%〜0%を0〜2.2点で採点
        pts_vh += _linear_score(pct_from_52w_high, -0.25, -0.01, 2.2) or 0.0
    if is_ath_breakout:
        pts_vh += 0.8
        reasons.append("上場来高値圏・更新")
    elif is_52w_high_breakout:
        pts_vh += 0.5
        reasons.append("52週高値圏・更新")
    if vol_ratio is not None:
        if vol_ratio >= 1.5 and (day_change_pct or 0) > 0:
            pts_vh += 1.0
            reasons.append(f"出来高急増を伴う上昇({vol_ratio:.1f}倍)")
        elif vol_ratio >= 1.1 and (day_change_pct or 0) >= 0:
            pts_vh += 0.5
    pts_vh = round(_clamp(pts_vh, 0.0, 4.0), 2)

    total_tech = round(pts_50 + pts_200 + pts_rs + pts_vh, 2)

    # 購入タイミング警戒判定（仕様書 Section 5 必須ルール）
    timing_warning = False
    timing_warning_reason = ""
    if (not above_sma50) and (not sma50_rising):
        timing_warning = True
        timing_status = "購入タイミング警戒（下向き50日線割れ）"
        timing_warning_reason = "50日移動平均線が下向きかつ株価が50日線より下にあり、ファンダメンタルズが高得点でも購入タイミングは警戒が必要です"
    elif not above_sma50:
        timing_status = "調整局面（50日線下・反転待ち）"
    elif above_sma50 and sma50_rising and (above_sma200 or sma200 is None) and total_tech >= 14:
        timing_status = "良好（上昇トレンド）"
    else:
        timing_status = "中立（トレンド形成中）"

    # チャート描画用：直近90営業日の終値＆SMA50ポイント（軽量化）
    chart_bars = bars[-90:]
    chart_series = []
    start_offset = max(0, len(bars) - 90)
    for idx_local, b in enumerate(chart_bars):
        abs_i = start_offset + idx_local
        s50_pt = statistics.mean(closes[max(0, abs_i - 49): abs_i + 1]) if abs_i >= 10 else None
        chart_series.append(
            {
                "d": b["date"],
                "c": round(b["close"], 2),
                "v": b["volume"],
                "s50": round(s50_pt, 2) if s50_pt is not None else None,
            }
        )

    return {
        "score": total_tech,
        "max_score": 20.0,
        "breakdown": {
            "sma50": pts_50,
            "sma200": pts_200,
            "rs": round(pts_rs, 2),
            "volume_high": pts_vh,
        },
        "timing_status": timing_status,
        "timing_warning": timing_warning,
        "timing_warning_reason": timing_warning_reason,
        "price": {
            "current": round(curr, 2),
            "prev_close": round(prev_close, 2),
            "day_change_pct": _round_opt((day_change_pct or 0) * 100, 2),
            "last_bar_date": bars[-1]["date"],
            "high_52w": _round_opt(w52_high, 2),
            "low_52w": _round_opt(w52_low, 2),
            "all_time_high": _round_opt(ath, 2),
            "avg_volume_20d": int(avg_vol_20),
            "last_volume": int(last_vol),
        },
        "indicators": {
            "sma50": round(sma50, 2),
            "sma50_rising": sma50_rising,
            "above_sma50": above_sma50,
            "dist_sma50_pct": _round_opt((dist_sma50 or 0) * 100, 2),
            "sma200": _round_opt(sma200, 2),
            "above_sma200": above_sma200,
            "golden_cross": golden_cross,
            "dist_sma200_pct": _round_opt(dist_sma200 * 100, 2) if dist_sma200 is not None else None,
            "ret_3m_pct": _round_opt(r3m * 100, 2) if r3m is not None else None,
            "ret_6m_pct": _round_opt(r6m * 100, 2) if r6m is not None else None,
            "ret_12m_pct": _round_opt(r12m * 100, 2) if r12m is not None else None,
            "rs_vs_spy_pct": _round_opt(rs_excess_weighted * 100, 2) if rs_excess_weighted is not None else None,
            "pct_from_52w_high": _round_opt(pct_from_52w_high * 100, 2) if pct_from_52w_high is not None else None,
            "is_52w_high_breakout": is_52w_high_breakout,
            "is_ath_breakout": is_ath_breakout,
            "volume_ratio": _round_opt(vol_ratio, 2),
            "is_vol_surge": is_vol_surge,
        },
        "chart": chart_series,
        "available_submetrics": avail_sub,
        "total_submetrics": 4,
        "reasons": reasons,
    }


# ------------------------------------------------------------------
# 3. 業種別ファンダメンタルズ採点（80点満点）＋欠損過大評価防止
# ------------------------------------------------------------------
def _score_bucket(sub_scores: List[Tuple[Optional[float], float]], max_pts: float) -> Tuple[float, int, int]:
    """
    (スコア, 配点上限) のリストから欠損を除外して正規化スコアを返す。
    ※欠損が多い場合は過大評価防止のため取得比率に応じた控えめ係数をかける。
    """
    avail_pts = 0.0
    avail_max = 0.0
    avail_cnt = 0
    total_cnt = len(sub_scores)
    for sc, mx in sub_scores:
        if sc is not None:
            avail_pts += sc
            avail_max += mx
            avail_cnt += 1
    if avail_max <= 0:
        return 0.0, 0, total_cnt
    raw_ratio = avail_pts / avail_max
    coverage_ratio = avail_cnt / total_cnt
    # 欠損があるカテゴリは、未取得分を満点扱いせず控えめ（中立以下0.45相当）に引き戻す
    adjusted_ratio = raw_ratio * coverage_ratio + 0.35 * (1.0 - coverage_ratio) if coverage_ratio < 1.0 else raw_ratio
    # ただし実際に取得した指標が低評価なら引き上げない
    final_ratio = min(raw_ratio, adjusted_ratio) if raw_ratio > 0.35 else raw_ratio * (0.7 + 0.3 * coverage_ratio)
    return round(_clamp(final_ratio * max_pts, 0.0, max_pts), 2), avail_cnt, total_cnt


def score_fundamentals(
    base: Dict[str, Any],
    peer_medians: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """
    ファンダメンタルズ 80点満点（業種別基準・赤字成長モード・欠損過大評価防止対応）
    """
    m = base["metrics"]
    e = base["earnings"]
    prof = base["profile"]
    ind = prof["industry_profile"]
    is_fin = ind in ("銀行", "保険", "金融")
    is_reit = ind == "REIT"
    is_hyper_growth = ind in ("半導体", "AIインフラ", "SaaS", "ソフトウェア", "サイバーセキュリティ", "宇宙", "量子コンピューター", "ロボティクス", "バイオ")
    is_unprof_growth = prof["is_unprofitable_growth"]

    reasons: List[str] = []
    qualitative_notes: List[str] = []

    # ① 売上成長力 (15点)
    rev_hi = 0.35 if is_hyper_growth else (0.15 if (is_fin or is_reit or ind in ("電力", "消費財")) else 0.25)
    rev_lo = -0.05
    b_rev, a1, t1 = _score_bucket(
        [
            (_linear_score(m["revenue_q_yoy"], rev_lo, rev_hi, 5.0), 5.0),
            (_linear_score(m["revenue_cagr_3y"] if m["revenue_cagr_3y"] is not None else m["revenue_yoy_ann"], rev_lo, rev_hi, 4.0), 4.0),
            (_linear_score(m["revenue_cagr_5y"], rev_lo, rev_hi * 0.9, 2.0), 2.0),
            (_linear_score(m["revenue_accel"], -0.10, 0.10, 2.0), 2.0),
            (_linear_score(float(m["consecutive_rev_years"]) if m["revenue"] is not None else None, 0.0, 4.0, 2.0), 2.0),
        ],
        15.0,
    )
    if m["revenue_q_yoy"] is not None and m["revenue_q_yoy"] >= 0.15:
        reasons.append(f"直近四半期売上成長率が+{m['revenue_q_yoy']*100:.1f}%と力強い")
    if m["consecutive_rev_years"] >= 3:
        reasons.append(f"{m['consecutive_rev_years']}期連続の増収を達成")

    # ② 利益成長力 (15点) - 赤字成長企業は利益率改善・黒字転換接近度で評価
    if is_unprof_growth:
        # 赤字成長企業モード: 利益率改善・粗利水準・予想成長で最大11点（黒字転換前のため満点制限）
        b_prof_raw, a2, t2 = _score_bucket(
            [
                (_linear_score(m["margin_improvement"], -0.08, 0.10, 5.0), 5.0),
                (_linear_score(m["gross_margin"], 0.30, 0.75, 4.0), 4.0),
                (_linear_score(e["fwd_eps_growth"], -0.20, 0.50, 3.0), 3.0),
                (3.0 if m["turned_profitable"] else 0.5, 3.0),
            ],
            11.0,
        )
        b_prof = b_prof_raw
        reasons.append("赤字成長企業モード適用（粗利益率・利益率改善・黒字化接近度で評価）")
    else:
        prof_hi = 0.35 if is_hyper_growth else 0.20
        turnaround_bonus = 2.0 if m["turned_profitable"] else (1.0 if (m["net_income"] or 0) > 0 else 0.0)
        b_prof, a2, t2 = _score_bucket(
            [
                (_linear_score(m["eps_growth"], -0.10, prof_hi, 5.0), 5.0),
                (_linear_score(m["op_growth"], -0.10, prof_hi, 4.0), 4.0),
                (_linear_score(m["ni_growth"], -0.10, prof_hi, 2.0), 2.0),
                (_linear_score(m["margin_improvement"], -0.04, 0.05, 2.0), 2.0),
                (_linear_score(m["operating_leverage"], 0.5, 2.2, 2.0) if m["operating_leverage"] is not None else turnaround_bonus, 2.0),
            ],
            15.0,
        )
        if m["turned_profitable"]:
            reasons.append("赤字から黒字転換を達成")
        elif m["eps_growth"] is not None and m["eps_growth"] >= 0.20:
            reasons.append(f"EPS成長率が+{m['eps_growth']*100:.1f}%と高水準")

    # ③ 収益性 (10点) - 業種別に基準調整
    gm_hi = 0.75 if ind in ("SaaS", "ソフトウェア", "サイバーセキュリティ", "製薬", "バイオ") else (0.55 if ind in ("半導体", "AIインフラ") else 0.40)
    om_hi = 0.30 if ind in ("SaaS", "ソフトウェア", "半導体", "製薬") else (0.20 if not is_fin else 0.25)
    roe_hi = 0.16 if is_fin else 0.25
    b_rent, a3, t3 = _score_bucket(
        [
            (_linear_score(m["roe"], 0.02, roe_hi, 2.5), 2.5),
            (_linear_score(m["roa"], 0.005 if is_fin else 0.02, 0.02 if is_fin else 0.14, 1.5), 1.5),
            (_linear_score(m["roic"], 0.04, 0.22, 2.0) if not is_fin else _linear_score(m["net_margin"], 0.05, 0.25, 2.0), 2.0),
            (_linear_score(m["gross_margin"], 0.15, gm_hi, 1.5) if not is_fin else None, 1.5),
            (_linear_score(m["op_margin"], 0.02, om_hi, 1.5), 1.5),
            (_linear_score(m["roic_minus_wacc"], -0.02, 0.14, 1.0) if not is_fin else None, 1.0),
        ],
        10.0,
    )
    if m["roic_minus_wacc"] is not None and m["roic_minus_wacc"] > 0.05:
        reasons.append(f"ROIC({m['roic']*100:.1f}%)がWACC({m['wacc']*100:.1f}%)を大きく上回り資本効率が高い")

    # ④ 財務健全性 (10点) - 銀行・保険・REIT・公益は負債構造の違いを考慮
    eq_lo, eq_hi = (0.06, 0.15) if is_fin else ((0.20, 0.50) if (is_reit or ind == "電力") else (0.15, 0.55))
    b_fin, a4, t4 = _score_bucket(
        [
            (_linear_score(m["equity_ratio"], eq_lo, eq_hi, 3.0), 3.0),
            (_linear_score(m["current_ratio"], 0.8, 2.2, 2.5) if not is_fin else None, 2.5),
            (_linear_score(m["net_cash_to_mcap"], -0.35, 0.15, 2.5) if not is_fin else None, 2.5),
            (_linear_score(m["net_debt_to_ebitda"], 0.0, 4.5, 2.0, invert=True) if (not is_fin and m["net_debt_to_ebitda"] is not None) else None, 2.0),
        ],
        10.0,
    )
    if m["net_cash"] is not None and m["net_cash"] > 0:
        reasons.append("現預金が有利子負債を上回る実質無借金（ネットキャッシュプラス）")

    # ⑤ キャッシュフロー (10点)
    b_cf, a5, t5 = _score_bucket(
        [
            (2.0 if (m["operating_cf"] is not None and m["operating_cf"] > 0) else (0.0 if m["operating_cf"] is not None else None), 2.0),
            (_linear_score(m["fcf_margin"], -0.02, 0.22, 2.5), 2.5),
            (_linear_score(m["fcf_growth"], -0.15, 0.30, 2.0), 2.0),
            (_linear_score(m["ocf_to_ni"], 0.6, 1.3, 1.5), 1.5),
            (_linear_score(m["sbc_to_rev"], 0.01, 0.18, 1.0, invert=True), 1.0),
            (_linear_score(m["dilution_rate"], -0.02, 0.06, 1.0, invert=True), 1.0),
        ],
        10.0,
    )
    if m["fcf_margin"] is not None and m["fcf_margin"] >= 0.15:
        reasons.append(f"FCFマージンが{m['fcf_margin']*100:.1f}%と現金創出力が高い")

    # ⑥ 競争優位性 (10点) - 定性一次資料未取得のため定量プロキシで最大8.5点上限＋根拠明記
    gm_stab_score = _linear_score(m["gm_stability_std"], 0.005, 0.08, 2.5, invert=True) if m["gm_stability_std"] is not None else None
    b_moat_raw, a6, t6 = _score_bucket(
        [
            (_linear_score(m["gross_margin"], 0.20, gm_hi, 3.0), 3.0),
            (_linear_score(m["roic_minus_wacc"], 0.0, 0.15, 2.5), 2.5),
            (gm_stab_score, 2.5),
            (_linear_score(m["rd_to_rev"], 0.02, 0.18, 2.0), 2.0),
        ],
        8.5,  # 定性一次資料（市場シェア・顧客解約率等）は無料API未取得のため上限8.5点（1.5点は評価保留）
    )
    b_moat = b_moat_raw
    qualitative_notes.append(
        "競争優位性（10点満点）: 無料APIでは市場シェア・顧客継続率の一次資料が未取得のため、SEC公式の粗利益率水準・長期安定性・ROIC-WACC超過・R&D投資率を定量プロキシ根拠として評価（定性分1.5点は評価保留・上限8.5点）"
    )

    # ⑦ 割安性 (5点) - 業種別＆同業他社比較
    peer_pe = (peer_medians or {}).get("forward_pe")
    peer_psr = (peer_medians or {}).get("psr")
    pe_rel = _safe_div(m["forward_pe"], peer_pe) if (m["forward_pe"] and peer_pe and peer_pe > 0) else None
    psr_rel = _safe_div(m["psr"], peer_psr) if (m["psr"] and peer_psr and peer_psr > 0) else None

    val_items: List[Tuple[Optional[float], float]] = []
    if is_fin:
        val_items = [
            (_linear_score(m["pbr"], 0.6, 2.4, 2.0, invert=True), 2.0),
            (_linear_score(m["forward_pe"] or m["trailing_pe"], 6.0, 18.0, 2.0, invert=True), 2.0),
            (_linear_score(pe_rel, 0.6, 1.4, 1.0, invert=True), 1.0),
        ]
    elif is_unprof_growth or ind in ("SaaS", "サイバーセキュリティ", "量子コンピューター", "宇宙", "バイオ"):
        val_items = [
            (_linear_score(m["psr"], 2.0, 16.0, 2.0, invert=True), 2.0),
            (_linear_score(psr_rel, 0.6, 1.5, 1.5, invert=True), 1.5),
            (_linear_score(m["fcf_yield"], 0.0, 0.06, 1.5), 1.5),
        ]
    else:
        val_items = [
            (_linear_score(m["forward_pe"] or m["trailing_pe"], 10.0, 38.0, 1.5, invert=True), 1.5),
            (_linear_score(m["peg"], 0.6, 2.4, 1.5, invert=True), 1.5),
            (_linear_score(m["ev_ebitda"], 6.0, 24.0, 1.0, invert=True), 1.0),
            (_linear_score(m["fcf_yield"], 0.01, 0.07, 0.5), 0.5),
            (_linear_score(pe_rel, 0.65, 1.35, 0.5, invert=True), 0.5),
        ]
    b_val, a7, t7 = _score_bucket(val_items, 5.0)

    # ⑧ 将来性 (5点) - 市場予想成長率・業績上方修正・R&D投資（定性TAM資料は評価保留注記）
    rev_trend_score = _linear_score(e["eps_rev_90d_pct"], -0.08, 0.10, 2.0)
    b_fut, a8, t8 = _score_bucket(
        [
            (_linear_score(e["fwd_rev_growth"], 0.0, 0.25, 1.5), 1.5),
            (_linear_score(e["fwd_eps_growth"], 0.0, 0.30, 1.5), 1.5),
            (rev_trend_score, 2.0),
        ],
        4.5,  # 定性的な新規事業・公式ガイダンス全文未取得分0.5点は評価保留
    )
    qualitative_notes.append(
        "将来性（5点満点）: アナリスト予想売上・EPS成長率および直近90日の業績予想修正トレンドを根拠に評価（定性TAM・経営者ガイダンス全文は未取得のため0.5点評価保留・上限4.5点）"
    )
    if e["eps_rev_90d_pct"] is not None and e["eps_rev_90d_pct"] > 0.03:
        reasons.append(f"過去90日で今期EPS予想が+{e['eps_rev_90d_pct']*100:.1f}%上方修正")

    funda_raw = round(b_rev + b_prof + b_rent + b_fin + b_cf + b_moat + b_val + b_fut, 2)
    avail_total = a1 + a2 + a3 + a4 + a5 + a6 + a7 + a8
    max_total = t1 + t2 + t3 + t4 + t5 + t6 + t7 + t8
    coverage_pct = round((avail_total / max_total) * 100.0, 1) if max_total > 0 else 0.0

    # 欠損による過大評価の防止キャップ
    if coverage_pct >= 75:
        confidence = "高"
        funda_final = funda_raw
    elif coverage_pct >= 50:
        confidence = "中"
        funda_final = min(funda_raw, 68.0)
    else:
        confidence = "低（データ不足）"
        funda_final = min(funda_raw, 52.0)

    return {
        "score": round(funda_final, 2),
        "raw_score": funda_raw,
        "max_score": 80.0,
        "breakdown": {
            "revenue_growth": {"score": b_rev, "max": 15, "label": "売上成長力"},
            "profit_growth": {"score": b_prof, "max": 15, "label": "利益成長力"},
            "profitability": {"score": b_rent, "max": 10, "label": "収益性"},
            "financial_health": {"score": b_fin, "max": 10, "label": "財務健全性"},
            "cashflow": {"score": b_cf, "max": 10, "label": "キャッシュフロー"},
            "moat": {"score": b_moat, "max": 10, "label": "競争優位性"},
            "valuation": {"score": b_val, "max": 5, "label": "割安性"},
            "future": {"score": b_fut, "max": 5, "label": "将来性"},
        },
        "available_submetrics": avail_total,
        "total_submetrics": max_total,
        "coverage_pct": coverage_pct,
        "confidence": confidence,
        "reasons": reasons,
        "qualitative_notes": qualitative_notes,
    }


# ------------------------------------------------------------------
# 4. 適正株価・割安度分析（セクション9: 複数手法を企業特性で使い分け）
# ------------------------------------------------------------------
def compute_valuation(
    base: Dict[str, Any],
    current_price: Optional[float],
    peer_medians: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    m = base["metrics"]
    e = base["earnings"]
    ind = base["profile"]["industry_profile"]
    shares = m["shares_outstanding"]
    if not current_price or current_price <= 0:
        return {"available": False, "note": "現在株価未取得のため理論株価を算出不可"}

    # 成長率の前提（実測または市場予想が一切ない場合は仮置きせず保留。超高成長株>80%も除外せず後段で安全クランプ）
    g_candidates = [
        x for x in (e["fwd_rev_growth"], e["fwd_eps_growth"], m["revenue_cagr_3y"], m["revenue_q_yoy"], m["revenue_yoy_ann"])
        if x is not None and -0.3 < x < 5.0
    ]
    g_base = _clamp(statistics.median(g_candidates), 0.03, 0.28) if g_candidates else None
    g_bear = max(0.01, g_base * 0.65) if g_base is not None else None
    g_bull = min(0.35, g_base * 1.30) if g_base is not None else None
    wacc = m["wacc"]  # 実測RF・Betaから算出できない場合は None（DCF法を保留）
    terminal_g = 0.028

    methods: List[Dict[str, Any]] = []

    # 1) DCF法（FCF正・発行株数・成長率実測・WACC実測がすべて揃う場合のみ）
    if m["fcf"] and m["fcf"] > 0 and shares and shares > 0 and g_base is not None and wacc is not None:
        def dcf_price(g_rate: float, disc: float) -> float:
            pv = 0.0
            cf = m["fcf"]
            for yr in range(1, 6):
                yr_g = g_rate * (1.0 - 0.08 * (yr - 1))
                cf *= (1.0 + yr_g)
                pv += cf / ((1.0 + disc) ** yr)
            tv = (cf * (1.0 + terminal_g)) / max(0.025, disc - terminal_g)
            pv += tv / ((1.0 + disc) ** 5)
            eq_val = pv + (m["net_cash"] or 0.0)
            return max(0.0, eq_val / shares)

        p_base = dcf_price(g_base, wacc)
        p_bear = dcf_price(g_bear, min(0.16, wacc + 0.015))
        p_bull = dcf_price(g_bull, max(0.06, wacc - 0.01))
        if p_base > 0:
            methods.append({"name": "DCF法", "base": round(p_base, 2), "bear": round(p_bear, 2), "bull": round(p_bull, 2)})

    # 2) 適正PER法
    eps_ref = m["forward_eps"] if (m["forward_eps"] and m["forward_eps"] > 0) else (m["eps_diluted"] if (m["eps_diluted"] and m["eps_diluted"] > 0) else None)
    if eps_ref and g_base is not None:
        fair_pe_base = _clamp(12.0 + g_base * 75.0, 10.0, 35.0)
        if ind in ("銀行", "保険"):
            fair_pe_base = _clamp(fair_pe_base, 8.0, 15.0)
        methods.append(
            {
                "name": "適正PER法",
                "base": round(eps_ref * fair_pe_base, 2),
                "bear": round(eps_ref * fair_pe_base * 0.80, 2),
                "bull": round(eps_ref * fair_pe_base * 1.20, 2),
                "assumption": f"想定適正PER {fair_pe_base:.1f}倍",
            }
        )

    # 3) PEG法（PEG=1.3を標準適正とする）
    if eps_ref and g_base is not None and g_base >= 0.05:
        peg_pe = _clamp(g_base * 100.0 * 1.3, 10.0, 40.0)
        methods.append(
            {
                "name": "PEG法",
                "base": round(eps_ref * peg_pe, 2),
                "bear": round(eps_ref * peg_pe * 0.78, 2),
                "bull": round(eps_ref * peg_pe * 1.22, 2),
                "assumption": "標準PEG 1.3倍基準",
            }
        )

    # 4) EV/EBITDA法（同業中央値EV/EBITDAが実測取得できた場合のみ）
    if m["ebitda"] and m["ebitda"] > 0 and shares and shares > 0 and ind not in ("銀行", "保険") and (peer_medians or {}).get("ev_ebitda"):
        peer_ev_eb = peer_medians["ev_ebitda"]
        target_ev_eb = _clamp(peer_ev_eb, 7.0, 26.0)
        eq_base = max(0.0, m["ebitda"] * target_ev_eb + (m["net_cash"] or 0.0))
        eq_bear = max(0.0, m["ebitda"] * target_ev_eb * 0.8 + (m["net_cash"] or 0.0))
        eq_bull = max(0.0, m["ebitda"] * target_ev_eb * 1.2 + (m["net_cash"] or 0.0))
        if eq_base > 0:
            methods.append(
                {
                    "name": "EV/EBITDA法",
                    "base": round(eq_base / shares, 2),
                    "bear": round(eq_bear / shares, 2),
                    "bull": round(eq_bull / shares, 2),
                    "assumption": f"同業実測中央値 {target_ev_eb:.1f}倍",
                }
            )

    # 5) FCF利回り法
    if m["fcf"] and m["fcf"] > 0 and shares and shares > 0:
        target_yield = 0.035 if ind in ("SaaS", "ソフトウェア", "半導体", "AIインフラ") else 0.05
        p_fcf = (m["fcf"] / target_yield) / shares
        methods.append(
            {
                "name": "FCF利回り法",
                "base": round(p_fcf, 2),
                "bear": round(p_fcf * 0.80, 2),
                "bull": round(p_fcf * 1.25, 2),
                "assumption": f"目標FCF利回り {target_yield*100:.1f}%",
            }
        )

    # 6) 同業他社比較法（PSRまたはPER中央値）
    if peer_medians:
        if eps_ref and peer_medians.get("forward_pe"):
            p_peer = eps_ref * peer_medians["forward_pe"]
            methods.append(
                {
                    "name": "同業他社比較(PER)",
                    "base": round(p_peer, 2),
                    "bear": round(p_peer * 0.85, 2),
                    "bull": round(p_peer * 1.15, 2),
                    "assumption": f"同業中央値PER {peer_medians['forward_pe']:.1f}倍",
                }
            )
        elif m["revenue"] and m["revenue"] > 0 and shares and shares > 0 and peer_medians.get("psr"):
            p_peer = (m["revenue"] * peer_medians["psr"]) / shares
            methods.append(
                {
                    "name": "同業他社比較(PSR)",
                    "base": round(p_peer, 2),
                    "bear": round(p_peer * 0.80, 2),
                    "bull": round(p_peer * 1.20, 2),
                    "assumption": f"同業中央値PSR {peer_medians['psr']:.1f}倍",
                }
            )

    if not methods:
        return {
            "available": False,
            "current_price": round(current_price, 2),
            "note": "利益・FCF・同業指標の不足により理論株価の算出を保留（赤字・初期成長企業等）",
        }

    # 外れ値を抑えるため中央値で統合理論株価を算出
    fair_base = round(statistics.median([x["base"] for x in methods]), 2)
    fair_bear = round(statistics.median([x["bear"] for x in methods]), 2)
    fair_bull = round(statistics.median([x["bull"] for x in methods]), 2)
    upside_pct = round(((fair_base - current_price) / current_price) * 100.0, 1)
    margin_of_safety_pct = round(((fair_base - current_price) / fair_base) * 100.0, 1) if fair_base > 0 else None

    if upside_pct >= 20:
        verdict = "割安"
    elif upside_pct >= 5:
        verdict = "やや割安"
    elif upside_pct >= -10:
        verdict = "適正水準"
    elif upside_pct >= -25:
        verdict = "やや割高"
    else:
        verdict = "割高"

    return {
        "available": True,
        "current_price": round(current_price, 2),
        "fair_value_base": fair_base,
        "fair_value_bear": fair_bear,
        "fair_value_bull": fair_bull,
        "upside_pct": upside_pct,
        "margin_of_safety_pct": margin_of_safety_pct,
        "verdict": verdict,
        "assumptions": {
            "growth_base_pct": round(g_base * 100, 1) if g_base is not None else None,
            "growth_bear_pct": round(g_bear * 100, 1) if g_bear is not None else None,
            "growth_bull_pct": round(g_bull * 100, 1) if g_bull is not None else None,
            "discount_rate_wacc_pct": round(wacc * 100, 2) if wacc is not None else None,
            "terminal_growth_pct": round(terminal_g * 100, 1),
        },
        "methods": methods,
    }


# ------------------------------------------------------------------
# 5. 3年後・5年後の株価予測シナリオ（セクション10）
# ------------------------------------------------------------------
def compute_scenarios(base: Dict[str, Any], current_price: Optional[float]) -> Dict[str, Any]:
    m = base["metrics"]
    e = base["earnings"]
    shares = m["shares_outstanding"]
    rev_0 = m["revenue"]
    eps_0 = m["forward_eps"] if (m["forward_eps"] and m["forward_eps"] > 0) else m["eps_diluted"]
    if not current_price or current_price <= 0:
        return {"available": False}

    g_candidates = [
        x for x in (e["fwd_rev_growth"], m["revenue_cagr_3y"], m["revenue_q_yoy"], m["revenue_yoy_ann"])
        if x is not None and -0.3 < x < 5.0
    ]
    if not g_candidates:
        return {"available": False, "note": "売上成長率の実測・予想データが不足しているため算出保留"}
    rev_g_base = _clamp(statistics.median(g_candidates), 0.03, 0.30)
    eps_g_candidates = [
        x for x in (e["fwd_eps_growth"], m["eps_cagr_3y"], m["eps_growth"])
        if x is not None and -0.3 < x < 5.0
    ]
    eps_g_base = _clamp(statistics.median(eps_g_candidates), rev_g_base * 0.8, 0.35) if eps_g_candidates else rev_g_base

    cur_pe = m["forward_pe"] or m["trailing_pe"]
    base_pe = _clamp((cur_pe * 0.5 + (14.0 + eps_g_base * 60.0) * 0.5), 10.0, 38.0) if cur_pe else _clamp(14.0 + eps_g_base * 60.0, 10.0, 35.0)

    def build_horizon(years: int) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        configs = {
            "bear": {"label": "弱気", "rg": max(0.0, rev_g_base * 0.6), "eg": max(0.0, eps_g_base * 0.6), "pe": max(8.0, base_pe * 0.78)},
            "base": {"label": "標準", "rg": rev_g_base, "eg": eps_g_base, "pe": base_pe},
            "bull": {"label": "強気", "rg": min(0.45, rev_g_base * 1.35), "eg": min(0.50, eps_g_base * 1.35), "pe": min(48.0, base_pe * 1.22)},
        }
        for key, cfg in configs.items():
            proj_rev = rev_0 * ((1.0 + cfg["rg"]) ** years) if rev_0 and rev_0 > 0 else None
            if eps_0 and eps_0 > 0:
                proj_eps = eps_0 * ((1.0 + cfg["eg"]) ** years)
                proj_price = proj_eps * cfg["pe"]
            elif proj_rev and shares and shares > 0:
                # 赤字企業は将来純利益率10%を仮定せず、PSRベースで算出して明示
                cur_psr = m["psr"] or 4.0
                proj_psr = _clamp(cur_psr * (0.75 if key == "bear" else (0.90 if key == "base" else 1.05)), 1.5, 12.0)
                proj_eps = None
                proj_price = (proj_rev * proj_psr) / shares
            else:
                proj_eps = None
                proj_price = None

            proj_mcap = (proj_price * shares) if (proj_price and shares) else None
            upside = ((proj_price - current_price) / current_price * 100.0) if proj_price else None
            cagr_ret = (((proj_price / current_price) ** (1.0 / years) - 1.0) * 100.0) if (proj_price and proj_price > 0) else None
            out[key] = {
                "label": cfg["label"],
                "rev_growth_pct": round(cfg["rg"] * 100, 1),
                "eps_growth_pct": round(cfg["eg"] * 100, 1),
                "target_pe": round(cfg["pe"], 1),
                "projected_revenue": round(proj_rev, 0) if proj_rev else None,
                "projected_eps": round(proj_eps, 2) if proj_eps else None,
                "projected_market_cap": round(proj_mcap, 0) if proj_mcap else None,
                "projected_price": round(proj_price, 2) if proj_price else None,
                "upside_pct": round(upside, 1) if upside is not None else None,
                "cagr_pct": round(cagr_ret, 1) if cagr_ret is not None else None,
            }
        return out

    return {
        "available": True,
        "base_inputs": {
            "current_price": round(current_price, 2),
            "revenue": rev_0,
            "eps": round(eps_0, 2) if eps_0 else None,
            "shares": shares,
            "default_eps_growth_pct": round(eps_g_base * 100, 1),
            "default_rev_growth_pct": round(rev_g_base * 100, 1),
            "default_pe": round(base_pe, 1),
        },
        "year3": build_horizon(3),
        "year5": build_horizon(5),
    }


# ------------------------------------------------------------------
# 6. テンバガー発掘スコア（別軸100点満点）＋10倍達成逆算（セクション11）
# ------------------------------------------------------------------
def compute_tenbagger(base: Dict[str, Any], funda_result: Dict[str, Any]) -> Dict[str, Any]:
    m = base["metrics"]
    prof = base["profile"]
    mcap = prof["market_cap"]
    ind = prof["industry_profile"]

    # 時価総額の成長余地（小型〜中型ほど高得点、1兆ドル超は10倍難易度極めて高）
    if mcap is None:
        s_mcap = None
    elif mcap <= 2e9:
        s_mcap = 20.0
    elif mcap <= 10e9:
        s_mcap = 17.0
    elif mcap <= 30e9:
        s_mcap = 13.0
    elif mcap <= 100e9:
        s_mcap = 8.0
    elif mcap <= 300e9:
        s_mcap = 4.0
    else:
        s_mcap = 1.0

    growth_ref = m["revenue_q_yoy"] if m["revenue_q_yoy"] is not None else m["revenue_yoy_ann"]
    s_rev = _linear_score(growth_ref, 0.05, 0.45, 20.0)
    s_gm = _linear_score(m["gross_margin"], 0.25, 0.75, 12.0)
    s_rd = _linear_score(m["rd_to_rev"], 0.02, 0.22, 10.0)
    s_lev = _linear_score(m["operating_leverage"], 0.8, 2.5, 10.0) if m["operating_leverage"] is not None else _linear_score(m["margin_improvement"], -0.02, 0.08, 10.0)
    s_fin = _linear_score(m["equity_ratio"], 0.20, 0.65, 8.0)
    s_moat = _linear_score(funda_result["breakdown"]["moat"]["score"], 2.0, 8.5, 8.0)
    s_insider = _linear_score(m["held_percent_insiders"], 0.005, 0.15, 6.0)
    s_dil = _linear_score(m["dilution_rate"], -0.01, 0.08, 6.0, invert=True)

    tb_score, avail, total = _score_bucket(
        [
            (s_mcap, 20.0), (s_rev, 20.0), (s_gm, 12.0), (s_rd, 10.0),
            (s_lev, 10.0), (s_fin, 8.0), (s_moat, 8.0), (s_insider, 6.0), (s_dil, 6.0),
        ],
        100.0,
    )
    # 大型株（3000億ドル超）は10倍候補スコアの上限を抑制
    if mcap and mcap > 300e9:
        tb_score = min(tb_score, 45.0)
    elif mcap and mcap > 100e9:
        tb_score = min(tb_score, 62.0)

    # 10倍達成に必要な数値の逆算（達成確率は根拠なく数値化しない・純利益率欠損時は仮置きせず保留）
    target_mcap_10x = mcap * 10.0 if mcap else None
    assumed_exit_pe = 25.0 if ind in ("半導体", "AIインフラ", "SaaS", "ソフトウェア", "サイバーセキュリティ", "宇宙", "ロボティクス") else 20.0
    assumed_net_margin = _clamp(m["net_margin"], 0.08, 0.35) if (m["net_margin"] is not None and m["net_margin"] > 0) else None
    req_net_income = (target_mcap_10x / assumed_exit_pe) if target_mcap_10x else None
    req_revenue = (req_net_income / assumed_net_margin) if (req_net_income and assumed_net_margin) else None
    req_eps = (req_net_income / m["shares_outstanding"]) if (req_net_income and m["shares_outstanding"]) else None
    req_rev_cagr_5y = _cagr(req_revenue, m["revenue"], 5) if (req_revenue and m["revenue"] and m["revenue"] > 0) else None
    req_rev_cagr_10y = _cagr(req_revenue, m["revenue"], 10) if (req_revenue and m["revenue"] and m["revenue"] > 0) else None

    return {
        "score": round(tb_score, 1),
        "max_score": 100.0,
        "coverage_pct": round(avail / total * 100.0, 1),
        "reverse_calc": {
            "target_market_cap": round(target_mcap_10x, 0) if target_mcap_10x else None,
            "assumed_exit_pe": assumed_exit_pe,
            "assumed_net_margin_pct": round(assumed_net_margin * 100, 1) if assumed_net_margin is not None else None,
            "required_net_income": round(req_net_income, 0) if req_net_income else None,
            "required_revenue": round(req_revenue, 0) if req_revenue else None,
            "required_eps": round(req_eps, 2) if req_eps else None,
            "required_rev_cagr_5y_pct": round(req_rev_cagr_5y * 100, 1) if req_rev_cagr_5y is not None else None,
            "required_rev_cagr_10y_pct": round(req_rev_cagr_10y * 100, 1) if req_rev_cagr_10y is not None else None,
        },
        "probability_note": "達成確率は根拠のない推測を避けるため数値化していません（逆算条件と現在成長率の比較で判断してください）。",
    }


# ------------------------------------------------------------------
# 7. リスク検出（5段階・Altman Z / Piotroski F / Beneish M / ランウェイ）
# ------------------------------------------------------------------
def compute_risks(base: Dict[str, Any]) -> Dict[str, Any]:
    m = base["metrics"]
    e = base["earnings"]
    prof = base["profile"]
    ind = prof["industry_profile"]
    is_fin_or_reit = ind in ("銀行", "保険", "金融", "REIT")

    warnings: List[Dict[str, str]] = []
    severity_points = 0

    # 1) Altman Z-Score（金融・REIT以外。全必須項目が揃っている場合のみ厳密算出、欠損時は算出不可）
    altman_z = None
    altman_missing: List[str] = []
    if is_fin_or_reit:
        altman_zone = "算出不可（金融/REIT対象外）"
    else:
        req_z = [
            ("総資産", m["total_assets"]),
            ("総負債", m["total_liabilities"]),
            ("流動資産", m["current_assets"]),
            ("流動負債", m["current_liabilities"]),
            ("利益剰余金", m["retained_earnings"]),
            ("営業利益(EBIT)", m["operating_income"]),
            ("売上高", m["revenue"]),
            ("時価総額", prof["market_cap"]),
        ]
        altman_missing = [lbl for lbl, val in req_z if val is None]
        if not altman_missing and m["total_assets"] > 0 and m["total_liabilities"] > 0:
            wc = m["current_assets"] - m["current_liabilities"]
            z = (
                1.2 * (wc / m["total_assets"])
                + 1.4 * (m["retained_earnings"] / m["total_assets"])
                + 3.3 * (m["operating_income"] / m["total_assets"])
                + 0.6 * (prof["market_cap"] / m["total_liabilities"])
                + 1.0 * (m["revenue"] / m["total_assets"])
            )
            altman_z = round(z, 2)
            if z < 1.81:
                altman_zone = "危険圏 (<1.81)"
                severity_points += 3
                warnings.append({"category": "倒産・財務ストレス警戒", "detail": f"Altman Z-Score が {altman_z}（警戒基準 1.81 未満）"})
            elif z < 2.99:
                altman_zone = "注意圏 (1.81-2.99)"
                severity_points += 1
            else:
                altman_zone = "安全圏 (≥2.99)"
        else:
            altman_zone = f"算出不可（欠損: {', '.join(altman_missing[:3])}）" if altman_missing else "算出不可"

    # 2) Piotroski F-Score (0〜9点。全9項目が揃っている場合のみ正式算出、1項目でも欠損時は算出不可)
    f_pts = 0
    f_avail = 0
    f_missing: List[str] = []
    if m["net_income"] is not None:
        f_avail += 1
        if m["net_income"] > 0:
            f_pts += 1
    else:
        f_missing.append("純利益")

    if m["operating_cf"] is not None:
        f_avail += 1
        if m["operating_cf"] > 0:
            f_pts += 1
    else:
        f_missing.append("営業CF")

    if m["roa"] is not None and m["net_income_prev"] is not None and m["total_assets_prev"] and m["total_assets_prev"] > 0:
        f_avail += 1
        if m["roa"] > (m["net_income_prev"] / m["total_assets_prev"]):
            f_pts += 1
    else:
        f_missing.append("ROA前年比")

    if m["operating_cf"] is not None and m["net_income"] is not None:
        f_avail += 1
        if m["operating_cf"] > m["net_income"]:
            f_pts += 1
    else:
        f_missing.append("営業CF>純利益")

    if m["lt_debt"] is not None and m["lt_debt_prev"] is not None and m["total_assets"] and m["total_assets_prev"] and m["total_assets"] > 0 and m["total_assets_prev"] > 0:
        f_avail += 1
        if (m["lt_debt"] / m["total_assets"]) <= (m["lt_debt_prev"] / m["total_assets_prev"]):
            f_pts += 1
    else:
        f_missing.append("長期負債比率改善")

    if m["current_ratio"] is not None and m["current_assets_prev"] is not None and m["current_liabilities_prev"] and m["current_liabilities_prev"] > 0:
        f_avail += 1
        if m["current_ratio"] > (m["current_assets_prev"] / m["current_liabilities_prev"]):
            f_pts += 1
    else:
        f_missing.append("流動比率改善")

    if m["dilution_rate"] is not None:
        f_avail += 1
        if m["dilution_rate"] <= 0.01:
            f_pts += 1
    else:
        f_missing.append("株式非希薄化")

    if m["gross_margin"] is not None and m["gross_margin_prev"] is not None:
        f_avail += 1
        if m["gross_margin"] > m["gross_margin_prev"]:
            f_pts += 1
    else:
        f_missing.append("粗利益率改善")

    if m["revenue"] and m["revenue_prev"] and m["total_assets"] and m["total_assets_prev"] and m["total_assets"] > 0 and m["total_assets_prev"] > 0:
        f_avail += 1
        if (m["revenue"] / m["total_assets"]) > (m["revenue_prev"] / m["total_assets_prev"]):
            f_pts += 1
    else:
        f_missing.append("総資産回転率改善")

    if f_avail == 9:
        piotroski_f = f_pts
        piotroski_status = "健全 (7-9点)" if f_pts >= 7 else ("中立 (4-6点)" if f_pts >= 4 else "警戒 (0-3点)")
    else:
        piotroski_f = None
        piotroski_status = f"算出不可 ({f_avail}/9項目・欠損: {', '.join(f_missing[:3])})"

    if piotroski_f is not None and piotroski_f <= 2:
        severity_points += 2
        warnings.append({"category": "財務トレンド悪化", "detail": f"Piotroski F-Score が {piotroski_f}/9点（低水準）"})

    # 3) Beneish M-Score（必須項目が揃った場合のみ算出。欠損時の1.0仮置き禁止）
    beneish_m = None
    beneish_status = "算出不可（金融/REIT対象外）" if is_fin_or_reit else "算出不可（必要BS/PL明細不足）"
    if (
        not is_fin_or_reit
        and m["revenue"] and m["revenue_prev"] and m["revenue"] > 0 and m["revenue_prev"] > 0
        and m["total_assets"] and m["total_assets_prev"] and m["total_assets"] > 0 and m["total_assets_prev"] > 0
        and m["ar_0"] is not None and m["ar_1"] and m["ar_1"] > 0
        and m["gross_margin"] and m["gross_margin_prev"] and m["gross_margin"] > 0
        and m["current_assets"] is not None and m["current_assets_prev"] is not None
        and m["ppe_0"] is not None and m["ppe_1"] is not None
        and m["sga_0"] is not None and m["sga_1"] and m["sga_1"] > 0
        and m["total_liabilities"] is not None and m["total_liabilities_prev"] and m["total_liabilities_prev"] > 0
        and m["net_income"] is not None and m["operating_cf"] is not None
    ):
        sgi = m["revenue"] / m["revenue_prev"]
        dsri = (m["ar_0"] / m["revenue"]) / (m["ar_1"] / m["revenue_prev"])
        gmi = m["gross_margin_prev"] / m["gross_margin"]
        aq0 = max(0.0, 1.0 - (m["current_assets"] + m["ppe_0"]) / m["total_assets"])
        aq1 = max(0.0, 1.0 - (m["current_assets_prev"] + m["ppe_1"]) / m["total_assets_prev"])
        aqi = (aq0 / aq1) if aq1 > 0.01 else 1.0
        depi = (
            ((m["dep_1"] / (m["dep_1"] + m["ppe_1"])) / (m["dep_0"] / (m["dep_0"] + m["ppe_0"])))
            if (m["dep_0"] and m["dep_1"] and m["dep_0"] > 0 and m["dep_1"] > 0 and (m["dep_0"] + m["ppe_0"]) > 0 and (m["dep_1"] + m["ppe_1"]) > 0)
            else 1.0
        )
        sgai = (m["sga_0"] / m["revenue"]) / (m["sga_1"] / m["revenue_prev"])
        lvgi = (m["total_liabilities"] / m["total_assets"]) / (m["total_liabilities_prev"] / m["total_assets_prev"])
        tata = (m["net_income"] - m["operating_cf"]) / m["total_assets"]
        m_val = -4.84 + 0.92 * dsri + 0.528 * gmi + 0.404 * aqi + 0.892 * sgi + 0.115 * depi - 0.172 * sgai + 4.679 * tata - 0.327 * lvgi
        beneish_m = round(m_val, 2)
        if beneish_m > -1.78:
            beneish_status = "警戒水準 (>-1.78)"
            severity_points += 2
            warnings.append({"category": "会計品質・粉飾警戒指標", "detail": f"Beneish M-Score が {beneish_m}（警戒目安 -1.78 超。異常増加や発生高を確認推奨）"})
        else:
            beneish_status = "通常水準 (≤-1.78)"

    # 4) キャッシュランウェイ（営業CFが赤字の場合）
    cash_runway_years = None
    if m["operating_cf"] is not None and m["operating_cf"] < 0 and m["total_cash"] is not None:
        cash_runway_years = round(m["total_cash"] / abs(m["operating_cf"]), 1)
        if cash_runway_years < 1.5:
            severity_points += 3
            warnings.append({"category": "資金枯渇・増資リスク", "detail": f"キャッシュランウェイ約 {cash_runway_years} 年（現預金に対し営業CF赤字が大きい）"})
        elif cash_runway_years < 3.0:
            severity_points += 1
            warnings.append({"category": "資金余力注意", "detail": f"キャッシュランウェイ約 {cash_runway_years} 年"})

    # 5) 個別リスクチェック
    if m["ar_growth"] is not None and m["revenue_yoy_ann"] is not None and (m["ar_growth"] - m["revenue_yoy_ann"]) > 0.25:
        severity_points += 1
        warnings.append({"category": "売掛金異常増加", "detail": f"売掛金が前年比+{m['ar_growth']*100:.1f}%と売上成長(+{m['revenue_yoy_ann']*100:.1f}%)を大幅に上回る"})
    if m["inv_growth"] is not None and m["revenue_yoy_ann"] is not None and (m["inv_growth"] - m["revenue_yoy_ann"]) > 0.30:
        severity_points += 1
        warnings.append({"category": "棚卸資産異常増加", "detail": f"棚卸資産が前年比+{m['inv_growth']*100:.1f}%と売上成長を上回る"})
    if m["sbc_to_rev"] is not None and m["sbc_to_rev"] > 0.15:
        severity_points += 1
        warnings.append({"category": "株式報酬過多", "detail": f"株式報酬(SBC)が売上高の{m['sbc_to_rev']*100:.1f}%を占める"})
    if m["dilution_rate"] is not None and m["dilution_rate"] > 0.05:
        severity_points += 2
        warnings.append({"category": "株式希薄化リスク", "detail": f"発行済株式数が前年比+{m['dilution_rate']*100:.1f}%増加"})
    if m["operating_cf"] is not None and m["net_income"] is not None and m["net_income"] > 0 and m["operating_cf"] < m["net_income"] * 0.5:
        severity_points += 2
        warnings.append({"category": "営業CF悪化・利益との乖離", "detail": "純利益に対して営業キャッシュフローが半分未満"})
    if not is_fin_or_reit and m["net_debt_to_ebitda"] is not None and m["net_debt_to_ebitda"] > 4.5:
        severity_points += 2
        warnings.append({"category": "過剰債務", "detail": f"純有利子負債/EBITDAが {m['net_debt_to_ebitda']:.1f}倍"})
    if e["eps_rev_90d_pct"] is not None and e["eps_rev_90d_pct"] < -0.10:
        severity_points += 1
        warnings.append({"category": "業績下方修正", "detail": f"過去90日で今期EPS予想が{e['eps_rev_90d_pct']*100:.1f}%下方修正"})

    # インサイダー大量売却チェック（Yahoo insiderTransactions）
    sale_txs = [
        tx for tx in (m.get("insider_transactions") or [])
        if tx.get("text") and ("sale" in str(tx["text"]).lower() or "sold" in str(tx["text"]).lower())
    ]
    total_sale_val = sum(_safe_float(tx.get("value")) or 0.0 for tx in sale_txs)
    if len(sale_txs) >= 5 and prof["market_cap"] and total_sale_val > max(20e6, prof["market_cap"] * 0.002):
        severity_points += 1
        warnings.append({"category": "インサイダー売却増加", "detail": f"直近リスト内で{len(sale_txs)}件の売却取引を検出（合計約${total_sale_val/1e6:.1f}M）"})

    # 5段階リスクレベル
    if severity_points >= 6:
        level, label = 5, "極めて高い（要厳重警戒）"
    elif severity_points >= 4:
        level, label = 4, "高い（警戒）"
    elif severity_points >= 2:
        level, label = 3, "中（注意）"
    elif severity_points >= 1:
        level, label = 2, "やや低"
    else:
        level, label = 1, "低"

    return {
        "level": level,
        "label": label,
        "severity_points": severity_points,
        "altman_z": altman_z,
        "altman_zone": altman_zone,
        "piotroski_f": piotroski_f,
        "piotroski_avail": f_avail,
        "piotroski_status": piotroski_status,
        "beneish_m": beneish_m,
        "beneish_status": beneish_status,
        "cash_runway_years": cash_runway_years,
        "warnings": warnings,
        "disclaimer": "※これらの警戒指標は統計的スクリーニングであり、単独で不正会計や倒産を断定するものではありません。必ずSEC公式提出書類（10-K/10-Q）をご確認ください。",
    }


# ------------------------------------------------------------------
# 8. 全銘柄2パス分析統合＆20種類ランキング自動生成
# ------------------------------------------------------------------
def finalize_all_stocks(
    raw_items: List[Dict[str, Any]],
    hist_comp: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """
    パス1で集めた全銘柄のメトリクスから業種別中央値を算出し、
    パス2で同業他社比較込みの最終スコア・適正株価・シナリオ・テンバガー・リスク・前回変化を確定する。
    """
    # 業種別中央値計算
    by_ind: Dict[str, Dict[str, List[float]]] = {}
    for item in raw_items:
        ind = item["base"]["profile"]["industry_profile"]
        m = item["base"]["metrics"]
        bucket = by_ind.setdefault(ind, {"forward_pe": [], "psr": [], "ev_ebitda": [], "roe": [], "gross_margin": []})
        if m["forward_pe"] and 2 < m["forward_pe"] < 150:
            bucket["forward_pe"].append(m["forward_pe"])
        if m["psr"] and 0.1 < m["psr"] < 60:
            bucket["psr"].append(m["psr"])
        if m["ev_ebitda"] and 2 < m["ev_ebitda"] < 100:
            bucket["ev_ebitda"].append(m["ev_ebitda"])
        if m["roe"] is not None and -1 < m["roe"] < 2:
            bucket["roe"].append(m["roe"])
        if m["gross_margin"] is not None and 0 < m["gross_margin"] <= 1:
            bucket["gross_margin"].append(m["gross_margin"])

    peer_medians_map: Dict[str, Dict[str, float]] = {}
    for ind, b in by_ind.items():
        peer_medians_map[ind] = {
            k: round(statistics.median(v), 2) for k, v in b.items() if len(v) >= 2
        }

    prev_1d = hist_comp.get("prev_1d") or {}
    prev_1w = hist_comp.get("prev_1w") or {}
    prev_1m = hist_comp.get("prev_1m") or {}
    seen_before = hist_comp.get("seen_before") or set()

    analyzed: List[Dict[str, Any]] = []
    for item in raw_items:
        base = item["base"]
        tech = item["tech"]
        ticker = base["profile"]["ticker"]
        ind = base["profile"]["industry_profile"]
        peer_med = peer_medians_map.get(ind, {})

        funda = score_fundamentals(base, peer_med)
        curr_price = tech["price"].get("current")
        valuation = compute_valuation(base, curr_price, peer_med)
        scenarios = compute_scenarios(base, curr_price)
        tenbagger = compute_tenbagger(base, funda)
        risk = compute_risks(base)

        # 総合点（ファンダ80 + テクニカル20）＋欠損過大評価キャップ
        total_raw = round(funda["score"] + tech["score"], 2)
        total_avail = funda["available_submetrics"] + tech["available_submetrics"]
        total_subs = funda["total_submetrics"] + tech["total_submetrics"]
        overall_cov = round((total_avail / total_subs) * 100.0, 1) if total_subs > 0 else 0.0
        if overall_cov < 50:
            total_score = min(total_raw, 65.0)
            confidence = "低（データ不足）"
        elif overall_cov < 72:
            total_score = min(total_raw, 84.0)
            confidence = "中"
        else:
            total_score = total_raw
            confidence = "高"
        total_score = round(_clamp(total_score, 0.0, 100.0), 2)
        grade = _grade_from_score(total_score)

        # ファンダ評価と購入タイミング評価の分離
        funda_pct = round(funda["score"] / 80.0 * 100.0, 1)
        funda_grade = _grade_from_score(funda_pct)

        # 前回評価（前日・前週・前月）との変化
        p1d = prev_1d.get(ticker)
        p1w = prev_1w.get(ticker)
        p1m = prev_1m.get(ticker)
        score_delta_1d = round(total_score - p1d["total_score"], 2) if p1d else None
        score_delta_1w = round(total_score - p1w["total_score"], 2) if p1w else None
        score_delta_1m = round(total_score - p1m["total_score"], 2) if p1m else None
        is_new_discovery = (len(seen_before) > 0 and ticker not in seen_before) or (
            not base["profile"]["is_index_member"] and total_score >= 68
        )

        # 評価根拠まとめ
        reasons = (funda["reasons"][:4] + tech["reasons"][:2])[:6]

        analyzed.append(
            {
                "ticker": ticker,
                "profile": base["profile"],
                "price": tech["price"],
                "scores": {
                    "total": total_score,
                    "grade": grade,
                    "fundamental": funda["score"],
                    "fundamental_grade": funda_grade,
                    "technical": tech["score"],
                    "funda_breakdown": funda["breakdown"],
                    "tech_breakdown": tech["breakdown"],
                },
                "timing": {
                    "status": tech["timing_status"],
                    "warning": tech["timing_warning"],
                    "warning_reason": tech["timing_warning_reason"],
                },
                "data_quality": {
                    "coverage_pct": overall_cov,
                    "confidence": confidence,
                    "available_items": total_avail,
                    "total_items": total_subs,
                    "qualitative_notes": funda["qualitative_notes"],
                },
                "metrics": base["metrics"],
                "peer_medians": peer_med,
                "earnings": base["earnings"],
                "technical": tech["indicators"],
                "chart": tech.get("chart", []),
                "annual_series": base["annual_series"],
                "valuation": valuation,
                "scenarios": scenarios,
                "tenbagger": tenbagger,
                "risk": risk,
                "changes": {
                    "score_1d": score_delta_1d,
                    "score_1w": score_delta_1w,
                    "score_1m": score_delta_1m,
                    "prev_grade_1d": p1d["rank_grade"] if p1d else None,
                },
                "discovery": {
                    "is_new_discovery": is_new_discovery,
                },
                "reasons": reasons,
                "sources": base["sources"],
            }
        )

    analyzed.sort(key=lambda x: x["scores"]["total"], reverse=True)
    return analyzed


def compute_sector_summary(stocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """11セクター別の強弱・平均スコア・騰落率・代表銘柄を集計する。"""
    buckets: Dict[str, List[Dict[str, Any]]] = {s: [] for s in config.CANONICAL_11_SECTORS}
    for st in stocks:
        sec = st["profile"].get("sector_ja") or "未分類"
        buckets.setdefault(sec, []).append(st)

    result = []
    for sec_name, items in buckets.items():
        if not items and sec_name == "未分類":
            continue
        cnt = len(items)
        avg_total = round(statistics.mean([x["scores"]["total"] for x in items]), 1) if cnt else 0.0
        avg_funda = round(statistics.mean([x["scores"]["fundamental"] for x in items]), 1) if cnt else 0.0
        avg_tech = round(statistics.mean([x["scores"]["technical"] for x in items]), 1) if cnt else 0.0
        day_chgs = [x["price"]["day_change_pct"] for x in items if x["price"].get("day_change_pct") is not None]
        avg_day_chg = round(statistics.mean(day_chgs), 2) if day_chgs else 0.0
        rs_vals = [x["technical"]["rs_vs_spy_pct"] for x in items if x["technical"].get("rs_vs_spy_pct") is not None]
        avg_rs = round(statistics.mean(rs_vals), 2) if rs_vals else 0.0
        industries = sorted({x["profile"]["industry_profile"] for x in items})
        top_stock = max(items, key=lambda x: x["scores"]["total"]) if items else None
        result.append(
            {
                "sector_ja": sec_name,
                "count": cnt,
                "avg_total_score": avg_total,
                "avg_funda_score": avg_funda,
                "avg_tech_score": avg_tech,
                "avg_day_change_pct": avg_day_chg,
                "avg_rs_pct": avg_rs,
                "industries": industries,
                "top_ticker": top_stock["ticker"] if top_stock else None,
                "top_score": top_stock["scores"]["total"] if top_stock else None,
            }
        )
    result.sort(key=lambda x: (x["avg_rs_pct"], x["avg_total_score"]), reverse=True)
    return result


def generate_20_rankings(
    stocks: List[Dict[str, Any]],
    sector_summary: List[Dict[str, Any]],
    prev_ranks: Dict[str, Dict[str, int]],
) -> Dict[str, Dict[str, Any]]:
    """
    仕様書 Section 7 の 20種類の自動抽出ランキングをすべて生成。
    各ランキングに抽出条件・評価理由・前回順位・順位変動・スコア変動を付与する。
    """
    strong_sectors = {s["sector_ja"] for s in sector_summary[:4] if s["count"] > 0}
    prev_top100 = prev_ranks.get("01_overall_top100", {})

    def build_rank(
        rid: str,
        title: str,
        condition: str,
        filtered: List[Dict[str, Any]],
        sort_key,
        reason_fn,
        limit: int = 50,
        reverse: bool = True,
    ) -> Dict[str, Any]:
        ordered = sorted(filtered, key=sort_key, reverse=reverse)[:limit]
        prev_map = prev_ranks.get(rid, {})
        entries = []
        for pos, st in enumerate(ordered, start=1):
            t = st["ticker"]
            prev_pos = prev_map.get(t)
            rank_delta = (prev_pos - pos) if prev_pos is not None else None
            is_new_entry = bool(prev_map and prev_pos is None)
            entries.append(
                {
                    "rank": pos,
                    "ticker": t,
                    "name": st["profile"]["name"],
                    "sector_ja": st["profile"]["sector_ja"],
                    "industry_profile": st["profile"]["industry_profile"],
                    "price": st["price"].get("current"),
                    "day_change_pct": st["price"].get("day_change_pct"),
                    "total_score": st["scores"]["total"],
                    "funda_score": st["scores"]["fundamental"],
                    "tech_score": st["scores"]["technical"],
                    "grade": st["scores"]["grade"],
                    "timing_warning": st["timing"]["warning"],
                    "risk_level": st["risk"]["level"],
                    "coverage_pct": st["data_quality"]["coverage_pct"],
                    "prev_rank": prev_pos,
                    "rank_delta": rank_delta,
                    "score_delta_1d": st["changes"]["score_1d"],
                    "is_new_entry": is_new_entry,
                    "sort_value": round(float(sort_key(st)), 3),
                    "reason": reason_fn(st),
                }
            )
        return {
            "id": rid,
            "title": title,
            "condition": condition,
            "count": len(entries),
            "items": entries,
        }

    rankings: Dict[str, Dict[str, Any]] = {}

    # 01. 総合ランキング TOP100
    rankings["01_overall_top100"] = build_rank(
        "01_overall_top100",
        "01. 総合ランキング TOP100",
        "ファンダ80点＋テクニカル20点の総合スコア順（データ充足率50%以上優先）",
        [s for s in stocks if s["data_quality"]["coverage_pct"] >= 45],
        lambda s: s["scores"]["total"],
        lambda s: f"総合{s['scores']['total']}点 (F:{s['scores']['fundamental']}/T:{s['scores']['technical']})",
        limit=100,
    )

    # 02. ファンダ最強銘柄 TOP50
    rankings["02_funda_strongest"] = build_rank(
        "02_funda_strongest",
        "02. ファンダ最強銘柄 TOP50",
        "ファンダメンタルズスコア（80点満点）上位銘柄・データ充足率60%以上",
        [s for s in stocks if s["data_quality"]["coverage_pct"] >= 60],
        lambda s: s["scores"]["fundamental"],
        lambda s: f"ファンダ{s['scores']['fundamental']}/80点・ROE {(s['metrics']['roe'] or 0)*100:.1f}%",
        limit=50,
    )

    # 03. 高成長株 TOP50
    rankings["03_high_growth"] = build_rank(
        "03_high_growth",
        "03. 高成長株 TOP50",
        "直近四半期売上成長率または3年CAGRが12%以上、かつ売上・利益成長スコア上位",
        [
            s for s in stocks
            if ((s["metrics"]["revenue_q_yoy"] or 0) >= 0.12 or (s["metrics"]["revenue_cagr_3y"] or 0) >= 0.12)
        ],
        lambda s: s["scores"]["funda_breakdown"]["revenue_growth"]["score"] + s["scores"]["funda_breakdown"]["profit_growth"]["score"],
        lambda s: f"売上YoY {(s['metrics']['revenue_q_yoy'] or 0)*100:+.1f}%・成長スコア{s['scores']['funda_breakdown']['revenue_growth']['score']+s['scores']['funda_breakdown']['profit_growth']['score']:.1f}/30",
        limit=50,
    )

    # 04. 割安成長株 TOP50
    rankings["04_garp"] = build_rank(
        "04_garp",
        "04. 割安成長株 TOP50",
        "ファンダ50点以上かつ割安（PEG<1.8 または理論株価上昇余地+10%以上）",
        [
            s for s in stocks
            if s["scores"]["fundamental"] >= 48
            and (
                (s["metrics"]["peg"] is not None and 0 < s["metrics"]["peg"] <= 1.8)
                or (s["valuation"].get("available") and (s["valuation"].get("upside_pct") or 0) >= 10)
            )
        ],
        lambda s: (s["valuation"].get("upside_pct") or 0) * 0.4 + s["scores"]["fundamental"],
        lambda s: f"上昇余地 {s['valuation'].get('upside_pct', '-')}%・PEG {round(s['metrics']['peg'], 2) if s['metrics']['peg'] else '-'}",
        limit=50,
    )

    # 05. テンバガー候補 TOP30
    rankings["05_tenbagger"] = build_rank(
        "05_tenbagger",
        "05. テンバガー候補 TOP30",
        "時価総額3,000億ドル以下・テンバガー専用スコア（100点満点）上位",
        [s for s in stocks if (s["profile"]["market_cap"] or 0) <= 300e9],
        lambda s: s["tenbagger"]["score"],
        lambda s: f"テンバガースコア{s['tenbagger']['score']}点・時価総額${(s['profile']['market_cap'] or 0)/1e9:.1f}B",
        limit=30,
    )

    # 06. 好決算銘柄 TOP30
    rankings["06_good_earnings"] = build_rank(
        "06_good_earnings",
        "06. 好決算銘柄 TOP30",
        "直近決算EPS予想超過＋連続予想超過回数・売上成長が良好",
        [
            s for s in stocks
            if (s["earnings"]["latest_surprise_pct"] is not None and s["earnings"]["latest_surprise_pct"] > 0)
            and (s["metrics"]["revenue_q_yoy"] is None or s["metrics"]["revenue_q_yoy"] > 0.05)
        ],
        lambda s: (s["earnings"]["beat_streak"] * 12.0) + (s["earnings"]["latest_surprise_pct"] or 0) * 100.0 + s["scores"]["fundamental"] * 0.5,
        lambda s: f"EPSサプライズ {(s['earnings']['latest_surprise_pct'] or 0)*100:+.1f}%・{s['earnings']['beat_streak']}期連続超過",
        limit=30,
    )

    # 07. 決算サプライズ TOP30
    rankings["07_earnings_surprise"] = build_rank(
        "07_earnings_surprise",
        "07. 決算サプライズ TOP30",
        "直近四半期のEPSサプライズ率（実績 vs 市場予想）上位",
        [s for s in stocks if s["earnings"]["latest_surprise_pct"] is not None and s["earnings"]["latest_surprise_pct"] > 0.02],
        lambda s: (s["earnings"]["latest_surprise_pct"] or 0) * 100.0,
        lambda s: f"直近EPSサプライズ +{(s['earnings']['latest_surprise_pct'] or 0)*100:.1f}%",
        limit=30,
    )

    # 08. 業績上方修正 TOP30
    rankings["08_upward_revisions"] = build_rank(
        "08_upward_revisions",
        "08. 業績上方修正 TOP30",
        "過去90日または30日の今期EPS市場予想が上方修正されている銘柄",
        [
            s for s in stocks
            if (s["earnings"]["eps_rev_90d_pct"] is not None and s["earnings"]["eps_rev_90d_pct"] > 0.01)
            or (s["earnings"]["up_revisions_30d"] > s["earnings"]["down_revisions_30d"] and s["earnings"]["up_revisions_30d"] >= 2)
        ],
        lambda s: ((s["earnings"]["eps_rev_90d_pct"] or 0) * 100.0) + (s["earnings"]["up_revisions_30d"] - s["earnings"]["down_revisions_30d"]) * 1.5,
        lambda s: f"90日EPS予想変化 {(s['earnings']['eps_rev_90d_pct'] or 0)*100:+.1f}% (上方{s['earnings']['up_revisions_30d']}件/下方{s['earnings']['down_revisions_30d']}件)",
        limit=30,
    )

    # 09. 連続増収増益銘柄
    rankings["09_consecutive_growth"] = build_rank(
        "09_consecutive_growth",
        "09. 連続増収増益銘柄",
        "SEC年次決算で2期以上連続の増収かつ2期以上連続の増益を達成",
        [s for s in stocks if s["metrics"]["consecutive_rev_years"] >= 2 and s["metrics"]["consecutive_ni_years"] >= 2],
        lambda s: (s["metrics"]["consecutive_rev_years"] + s["metrics"]["consecutive_ni_years"]) * 10 + s["scores"]["fundamental"],
        lambda s: f"{s['metrics']['consecutive_rev_years']}期連続増収・{s['metrics']['consecutive_ni_years']}期連続増益",
        limit=40,
    )

    # 10. 黒字転換銘柄
    rankings["10_turnaround"] = build_rank(
        "10_turnaround",
        "10. 黒字転換銘柄",
        "前期赤字から直近決算（通期または四半期）で黒字転換を確認",
        [s for s in stocks if s["metrics"]["turned_profitable"]],
        lambda s: s["scores"]["total"],
        lambda s: f"黒字転換達成・総合{s['scores']['total']}点",
        limit=30,
    )

    # 11. ファンダ優良＋テクニカル良好
    rankings["11_funda_plus_tech"] = build_rank(
        "11_funda_plus_tech",
        "11. ファンダ優良＋テクニカル良好",
        "ファンダ55点以上かつテクニカル14点以上（50日線上向き＆株価上抜け・警告なし）",
        [
            s for s in stocks
            if s["scores"]["fundamental"] >= 55 and s["scores"]["technical"] >= 14 and not s["timing"]["warning"]
        ],
        lambda s: s["scores"]["total"],
        lambda s: f"F:{s['scores']['fundamental']}/80 + T:{s['scores']['technical']}/20・上昇トレンド",
        limit=40,
    )

    # 12. 強いセクターの有望銘柄
    rankings["12_strong_sector"] = build_rank(
        "12_strong_sector",
        "12. 強いセクターの有望銘柄",
        f"相対強度上位セクター（{', '.join(list(strong_sectors)[:4])}）内の総合スコア上位",
        [s for s in stocks if s["profile"]["sector_ja"] in strong_sectors and not s["timing"]["warning"]],
        lambda s: s["scores"]["total"],
        lambda s: f"強セクター({s['profile']['sector_ja']})・総合{s['scores']['total']}点",
        limit=40,
    )

    # 13. 52週高値更新銘柄
    rankings["13_52w_high"] = build_rank(
        "13_52w_high",
        "13. 52週高値更新銘柄",
        "現在株価が52週高値の98%以上（高値更新・ブレイクアウト圏）",
        [s for s in stocks if s["technical"].get("is_52w_high_breakout")],
        lambda s: s["scores"]["total"],
        lambda s: f"52週高値圏({s['technical'].get('pct_from_52w_high')}%差)・総合{s['scores']['total']}点",
        limit=40,
    )

    # 14. 上場来高値更新銘柄
    rankings["14_ath_high"] = build_rank(
        "14_ath_high",
        "14. 上場来高値更新銘柄",
        "現在株価が長期月足最大高値（上場来高値）の98%以上",
        [s for s in stocks if s["technical"].get("is_ath_breakout")],
        lambda s: s["scores"]["total"],
        lambda s: f"上場来高値圏(ATH:${s['price'].get('all_time_high')})・総合{s['scores']['total']}点",
        limit=30,
    )

    # 15. 出来高急増銘柄
    rankings["15_volume_surge"] = build_rank(
        "15_volume_surge",
        "15. 出来高急増銘柄",
        "直近出来高が20日平均の1.4倍以上かつ株価上昇（出来高倍率順）",
        [
            s for s in stocks
            if (s["technical"].get("volume_ratio") or 0) >= 1.4 and (s["price"].get("day_change_pct") or 0) > 0
        ],
        lambda s: s["technical"].get("volume_ratio") or 0,
        lambda s: f"出来高{s['technical'].get('volume_ratio')}倍・前日比+{s['price'].get('day_change_pct')}%",
        limit=30,
    )

    # 16. 指数外の隠れた成長株
    rankings["16_non_index_gems"] = build_rank(
        "16_non_index_gems",
        "16. 指数外の隠れた成長株",
        "S&P500・NASDAQ100未採用の指数外銘柄から高成長・高スコア銘柄を自動発掘",
        [s for s in stocks if not s["profile"]["is_index_member"]],
        lambda s: s["scores"]["total"],
        lambda s: f"指数外発掘・総合{s['scores']['total']}点・売上YoY {(s['metrics']['revenue_q_yoy'] or 0)*100:+.1f}%",
        limit=40,
    )

    # 17. 新規発掘銘柄
    rankings["17_new_discoveries"] = build_rank(
        "17_new_discoveries",
        "17. 新規発掘銘柄",
        "前回までに未分析だった新規追加・指数外有望銘柄（スコア順）",
        [s for s in stocks if s["discovery"]["is_new_discovery"]],
        lambda s: s["scores"]["total"],
        lambda s: f"NEW発掘・総合{s['scores']['total']}点",
        limit=30,
    )

    # 18. 新規ランクイン銘柄
    rankings["18_new_rank_in"] = build_rank(
        "18_new_rank_in",
        "18. 新規ランクイン銘柄",
        "前回営業日の総合TOP100圏外から新たにランクインした銘柄（初回は上位新規候補）",
        [
            s for s in stocks[:100]
            if (prev_top100 and s["ticker"] not in prev_top100) or (not prev_top100 and s["discovery"]["is_new_discovery"])
        ],
        lambda s: s["scores"]["total"],
        lambda s: "総合TOP100へ新規ランクイン" if prev_top100 else "初回スキャン有望候補",
        limit=30,
    )

    # 19. 前日比スコア急上昇銘柄
    rankings["19_score_surge"] = build_rank(
        "19_score_surge",
        "19. 前日比スコア急上昇銘柄",
        "前営業日比で総合スコアが上昇した銘柄（履歴蓄積後はスコア変動幅順、初回はRS急上昇順）",
        [s for s in stocks if (s["changes"]["score_1d"] is not None and s["changes"]["score_1d"] > 0)]
        or [s for s in stocks if (s["technical"].get("rs_vs_spy_pct") or 0) > 5],
        lambda s: s["changes"]["score_1d"] if s["changes"]["score_1d"] is not None else (s["technical"].get("rs_vs_spy_pct") or 0),
        lambda s: (
            f"前日比スコア {s['changes']['score_1d']:+.2f}pt"
            if s["changes"]["score_1d"] is not None
            else f"初回基準（対SPY相対強度 +{s['technical'].get('rs_vs_spy_pct')}%）"
        ),
        limit=30,
    )

    # 20. 業績悪化・危険銘柄
    rankings["20_risk_alert"] = build_rank(
        "20_risk_alert",
        "20. 業績悪化・危険銘柄",
        "財務・会計・希薄化・資金枯渇・業績下方修正の警戒指標が複数点灯（リスクレベル3以上）",
        [s for s in stocks if s["risk"]["level"] >= 3],
        lambda s: s["risk"]["severity_points"] * 10 + (100 - s["scores"]["fundamental"]),
        lambda s: f"リスクLv.{s['risk']['level']} ({' / '.join(w['category'] for w in s['risk']['warnings'][:2])})",
        limit=40,
    )

    return rankings
