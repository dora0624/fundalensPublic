"""FundaLens 生成済み実データ (fundalens.db & docs/data.json) 総合検証スクリプト。"""

from __future__ import annotations

import json
import sqlite3
import statistics
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "fundalens.db"
JSON_PATH = BASE_DIR / "docs" / "data.json"
HTML_PATH = BASE_DIR / "docs" / "index.html"


def main() -> None:
    assert DB_PATH.exists(), f"Missing {DB_PATH}"
    assert JSON_PATH.exists(), f"Missing {JSON_PATH}"
    assert HTML_PATH.exists(), f"Missing {HTML_PATH}"

    conn = sqlite3.connect(str(DB_PATH))
    db_counts = {
        tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        for tbl in ["market_universe", "sec_facts_cache", "yahoo_summary_cache", "price_cache", "daily_snapshots", "ranking_history", "pipeline_runs"]
    }
    conn.close()

    d = json.loads(JSON_PATH.read_text(encoding="utf-8"))
    stocks = d["stocks"]
    assert len(stocks) > 0, "No analyzed stocks"

    print("=== LIVE BUILD VERIFICATION REPORT ===")
    print(f"DB Path   : {DB_PATH} ({DB_PATH.stat().st_size:,} bytes)")
    print(f"JSON Path : {JSON_PATH} ({JSON_PATH.stat().st_size:,} bytes)")
    print(f"HTML Path : {HTML_PATH} ({HTML_PATH.stat().st_size:,} bytes)")
    print("DB Tables :", db_counts)
    print("Trade Date:", d["meta"]["trade_date"], "| Updated JST:", d["meta"]["updated_at_jst"])
    print("Benchmark :", d["meta"]["market_benchmark"])
    print("Macro     :", {k: v["value"] for k, v in d["meta"]["macro"].items()})

    covs = [s["data_quality"]["coverage_pct"] for s in stocks]
    z_ok = sum(1 for s in stocks if s["risk"]["altman_z"] is not None)
    f_ok = sum(1 for s in stocks if s["risk"]["piotroski_f"] is not None)
    warn_cnt = sum(1 for s in stocks if s["timing"]["warning"])
    print(f"Analyzed  : {len(stocks)} stocks | Coverage avg={statistics.mean(covs):.1f}% (min={min(covs):.1f}%, max={max(covs):.1f}%)")
    print(f"Risk Calc : Altman Z={z_ok}/{len(stocks)} (他は算出不可), Piotroski F(全9項目揃い)={f_ok}/{len(stocks)} (他は算出不可)")
    print(f"TimingAlert: 購入タイミング警戒={warn_cnt}/{len(stocks)}銘柄")

    print("\n--- ANALYZED STOCKS SAMPLE (REAL MARKET DATA) ---")
    for i, s in enumerate(stocks[:10], 1):
        z_str = str(s["risk"]["altman_z"]) if s["risk"]["altman_z"] is not None else "算出不可"
        f_str = f"{s['risk']['piotroski_f']}/9" if s["risk"]["piotroski_f"] is not None else f"算出不可({s['risk']['piotroski_avail']}/9)"
        t_badge = "購入タイミング警戒" if s["timing"]["warning"] else "良好/中立"
        print(
            f"{i:2d}. {s['ticker']:6s} | ${s['price']['current']:8.2f} | "
            f"{s['scores']['grade']:2s} {s['scores']['total']:5.1f} (F:{s['scores']['fundamental']:4.1f}/T:{s['scores']['technical']:4.1f}) | "
            f"Cov:{s['data_quality']['coverage_pct']:5.1f}% | Z:{z_str:>6s} | F:{f_str:>13s} | {t_badge}"
        )

    assert len(d["rankings"]) == 20, f"Expected 20 rankings, got {len(d['rankings'])}"

    print("\n--- 11 SECTORS SUMMARY ---")
    for sec in d["sectors"]:
        print(
            f"  {sec['sector_ja']:10s} | {sec['count']:3d}銘柄 | 平均総合:{sec['avg_total_score']:5.1f} | "
            f"RS:{sec['avg_rs_pct']:+6.2f}% | TOP:{sec['top_ticker']}({sec['top_score']})"
        )

    print("\n--- 20 RANKINGS SUMMARY ---")
    for k in sorted(d["rankings"].keys()):
        rk = d["rankings"][k]
        top3 = ", ".join(x["ticker"] for x in rk["items"][:3]) if rk["items"] else "-"
        print(f"  {rk['title']:28s}: {rk['count']:3d}件 | TOP3: {top3}")

    print("\n--- SERVER SMOKE TEST (docs/ serving) ---")
    proc = subprocess.Popen(
        [sys.executable, str(BASE_DIR / "server.py"), "--port", "18081", "--no-scheduler"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        time.sleep(1.5)
        for ep in ["/", "/data.json", "/api/status"]:
            with urllib.request.urlopen(f"http://127.0.0.1:18081{ep}", timeout=5) as r:
                body = r.read()
                assert r.status == 200
                print(f"  GET {ep}: status={r.status}, bytes={len(body):,}")
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    print("\nALL VERIFICATIONS PASSED!")


if __name__ == "__main__":
    main()
