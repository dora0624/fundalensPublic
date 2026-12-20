# FundaLens — 米国株ファンダメンタルズ分析・自動銘柄発掘アプリ（Aプラン・完全無料版）

**月額費用 0円・有料API契約なし・自動課金なし**で、実際の米国市場データ（SEC EDGAR / NasdaqTrader / FRED / Yahoo Finance 等）を毎営業日自動取得し、ファンダメンタルズ80点＋テクニカル20点で採点・20種類のランキングを自動生成する投資分析アプリです。

---

## ファイル構成

| ファイル | 役割 |
|---|---|
| `config.py` | 環境変数安全読込、無料枠ハード上限、11セクター・19業種分類、米国営業日・夏時間/冬時間判定 |
| `storage.py` | SQLiteデータベース（`fundalens.db`）：全上場ユニバース、7日間SECキャッシュ、日次スナップショット、20ランキング履歴、APIクォータログ |
| `feeds.py` | 実市場データ取得エンジン（SEC EDGAR 0.16s+待機 / NasdaqTrader / FRED / Yahoo・yfinance 50〜100銘柄チャンク分割＋リトライ） |
| `finance.py` | XBRL財務集計、19業種別ファンダ80点＋テクニカル20点採点、適正株価、3年/5年シナリオ、テンバガー逆算、リスク5段階（Altman Z / Piotroski F 厳密算出）、20ランキング生成 |
| `build.py` | 自動更新パイプライン本体（America/New_York 営業日・16:15以降・重複自動スキップ、`docs/data.json`＆`docs/index.html`原子的生成、失敗時前回維持） |
| `server.py` | ローカルWebサーバー配信・任意ティッカーのライブ分析API・バックグラウンド定期更新 |
| `template.html` | 日本語・白基調/ダークモード対応・スマホ/PC最適化ダッシュボードUI |
| `.github/workflows/daily_update.yml` | GitHub Actions 毎営業日自動更新＋GitHub Pages 自動公開ワークフロー |
| `setup_windows_task.ps1` | Windows タスクスケジューラ自動更新登録スクリプト |
| `SPEC_AND_STATUS.md` | 採点ロジック計算式・20ランキング抽出条件・無料自動更新インフラ比較・実装済み/未実装一覧 |

---

## クイックスタート（ローカル起動）

外部Pythonパッケージのインストールは**不要**です（Python 3.10+ 標準ライブラリのみで動作）。

### 1. 最新市場データの取得＆ダッシュボード生成
```powershell
# 少数テスト（環境変数 MAX_DEEP_ANALYZE で上限指定）
$env:MAX_DEEP_ANALYZE="20"; $env:SEC_USER_AGENT="FundaLens YourName your@email.com"; py build.py

# 第1段階（S&P500 + NASDAQ100 + 指数外成長候補）全件
py build.py --stage 1

# 第2段階（米国主要1,000銘柄）
py build.py --stage 2

# 第3段階（SEC登録済み米国上場全銘柄）
py build.py --stage 3
```

生成された `docs/index.html`（および `docs/data.json`）はブラウザで直接開くことも、ローカルサーバー・GitHub Pages 経由で開くこともできます。

### 2. ローカルWebサーバー起動（任意銘柄のライブ分析＆自動更新付き）
```powershell
py server.py --port 8080
```
ブラウザで `http://127.0.0.1:8080` を開きます。
サーバー稼働中は、検索欄から**米国上場7,000銘柄以上のどのティッカーでもオンデマンドでライブ取得・分析**できます。

---

## 完全自動更新の運用方法（アプリを閉じていても毎朝8時までに更新）

### おすすめ構成：GitHub Actions + GitHub Pages（月額 0円・24時間稼働）
無料Webサーバー（Render/Fly等）のスリープ問題を完全に解決します。

1. 本ディレクトリを GitHub リポジトリに push します（**`.env` は絶対にコミットしないこと**、`.gitignore` 済）。
2. リポジトリの `Settings > Pages` で Source を **GitHub Actions** に設定します。
3. （任意）`Settings > Secrets and variables > Actions` に以下を登録すると取得項目がさらに強化されます：
   - `SEC_USER_AGENT`（例: `FundaLens YourName your@email.com`）
   - `FRED_API_KEY`（無料登録：未設定でもFRED公式CSVで動作）
   - `FINNHUB_API_KEY`（無料枠：60req/分、最大8四半期の決算サプライズ拡張）
   - `FMP_API_KEY`（無料枠：250req/日・コード側で220回ハード上限）
   - `ALPHA_VANTAGE_API_KEY`（無料枠：25req/日・コード側で20回ハード上限）
4. 以後、毎営業日（UTC 21:30 / 22:30 の2枠cronで夏時間・冬時間対応、`build.py --scheduled` が米国東部時間 16:15 以降・営業日・重複なしを自動判定）日本時間 **朝6:30〜7:30頃** に自動更新され、GitHub Pages (`docs/`) を開くだけでスマホ・PCから最新ランキングを確認できます。取得失敗時は前回の正常な `docs/data.json` を上書きせず維持します。

### Windows ローカルPCでの自動更新
```powershell
.\setup_windows_task.ps1 -Stage 1 -TriggerTime "07:00"
```

---

## APIキーの安全管理と課金防止ポリシー

- すべてのAPIキーは `.env`（ローカル）または GitHub Secrets（クラウド）から読み込み、ソースコードには一切記述しません。
- `storage.py` の `api_usage_log` テーブルで日次リクエスト数を厳格カウントし、`config.py` の `API_QUOTA_LIMITS`（FMP: 220/日、Alpha Vantage: 20/日等）に到達した時点で自動的に呼び出しを停止します。
- 有料プランへの移行は一切自動化せず、必ずユーザーの明示的な承認制とします。
