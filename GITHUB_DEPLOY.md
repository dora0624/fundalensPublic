# GitHub Actions + GitHub Pages 公開・毎朝自動更新ガイド（月額0円）

この手順を一度だけ実施すると、**PCやアプリを閉じていても毎営業日・日本時間朝6:30〜7:30頃に自動で最新市場データが取得され、スマホ・PCのブラウザから最新ランキングを確認できる状態**が完成します。

---

## ステップ 1：GitHub で新規リポジトリを作成
1. [GitHub](https://github.com/new) を開きます。
2. Repository name に `fundalens` と入力します。
3. **Public**（GitHub Actions 無料枠が無制限・GitHub Pages 無料）または **Private**（月2,000分無料）を選択します。
   - ※ GitHub Free プランで GitHub Pages を使う場合は **Public** が無料です（APIキーはすべて Secrets 管理かつ `.gitignore` 済みなので安全です）。
4. 「Add a README file」等はチェックせず、空のまま **Create repository** を押します。

---

## ステップ 2：ローカルから GitHub へ初回 push
PowerShell で以下を実行します（`<あなたのGitHubユーザー名>` を置き換えてください）：

```powershell
cd C:\Users\mrpil\.gemini\antigravity\scratch\fundalens
git remote add origin https://github.com/<あなたのGitHubユーザー名>/fundalens.git
git branch -M main
git push -u origin main
```

---

## ステップ 3：GitHub Pages を有効化（1クリック）
1. GitHub のリポジトリ画面で **Settings** → 左メニューの **Pages** を開きます。
2. **Build and deployment > Source** を **`GitHub Actions`** に変更します。

---

## ステップ 4：Secrets の設定（推奨：`SEC_USER_AGENT`）
1. リポジトリの **Settings** → **Secrets and variables** → **Actions** → **New repository secret** を開きます。
2. 最低限、以下1つを設定することを推奨します（SEC EDGAR の利用規約に沿った識別ヘッダー）：
   - Name: `SEC_USER_AGENT`
   - Secret: `FundaLens YourName your-email@example.com`
3. （任意・無料枠で項目強化したい場合のみ）以下の無料APIキーを追加すると自動で有効化されます：
   - `FRED_API_KEY`（FRED無料キー：10Y-2Y利回り差やハイイールド債スプレッドまで安定取得）
   - `FINNHUB_API_KEY`（Finnhub無料キー：決算サプライズを最大8四半期へ拡張）
   - `FMP_API_KEY`（FMP無料キー：日次220回ハードキャップ）
   - `ALPHA_VANTAGE_API_KEY`（Alpha Vantage無料キー：日次20回ハードキャップ）

---

## ステップ 5：初回ワークフローを手動実行して公開確認
1. リポジトリ上部の **Actions** タブを開きます。
2. 左メニューの **FundaLens Daily US Market Update (Free Plan)** を選択します。
3. 右側の **Run workflow** → `stage: 1` のまま **Run workflow** をクリックします。
4. 約8〜12分で完了し、Pages の URL（`https://<あなたのGitHubユーザー名>.github.io/fundalens/`）で最新543銘柄のダッシュボードが公開されます。

---

## 毎営業日の自動更新スケジュール
- **夏時間 (EDT)**: UTC 21:30（NY 17:30 / **日本時間 06:30**）に自動更新完了。UTC 22:30 の2回目は重複判定で自動スキップ。
- **冬時間 (EST)**: UTC 21:30（NY 16:30 / **日本時間 06:30**）に自動更新完了。万一遅れた場合も UTC 22:30（**日本時間 07:30**）でバックアップ実行。
- **米国休場日（土日・NYSE祝日）**: `build.py --scheduled` が自動判定してスキップ。
- **取得障害時**: 前回の正常な `docs/data.json` と公開ページをそのまま維持します。
