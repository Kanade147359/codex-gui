# Codex CLI 更新通知のレビューと検証記録

> これは初回の検証記録です。後に判明した GUI 終了阻害と再検証の結果は [PR #30 の追補](cli-updates-pr30.md) を参照してください。

2026-12-12 に `2856ad4` を `main@8807c0f` と比較し、修正後の `48fe784` までを検証した。実行環境は WSL2 x86_64、Python 3.10.14、Codex CLI 0.177.3。検証には一時 DB、隔離したリポジトリ、偽の応答を使用した。

**Merge 判定は保留。** 本ブランチで確認した未修正の P0・P1 は各 0 件。P0 または P1 が 1 件でも残れば Merge 不可とする。以下は実装担当による再レビュー、独立した比較実装との照合、静的解析の結果。エージェントの同時実行枠が 1 つのため、別のレビュアーによる独立確認は未完了。

## 指摘と対応

| 優先度 | 再現条件と影響 | 対応 |
|---|---|---|
| P0 | 該当なし | — |
| P1 | 既存の `app/usage.py:turn_delta` で、入力が 14,240 → 14,340、出力が 5 → 15 と増えても、内訳だけが減ると過去分を再計上した | `0d727f4` で差分を 100 と 10 に保持。任意の内訳が欠測をまたぐときは不明。DB の必須列であるキャッシュヒット数が減った場合は保守的に 0 |
| P2 | 既存の Efficiency の料金計算対象に含まれないモデルの出力を含む総消費量が得られなかった | `0d727f4` で全記録の入力と出力を足した `total_tokens` を追加。Cached Input と Reasoning は足し直さない。料金計算用の集計は分離 |
| P2 | 実行ファイル交換後、起動時に以前の更新通知を返し得た。キャッシュに不整合な安定版判定を保存するとそのまま表示し得た | `48fe784` で比較結果を検証し、パス・配布元・ファイルの照合中は通知を出さない |
| P2 | ランチャーが大量出力すると `--version` の出力を無制限に保持した | `48fe784` で上限を 4 KiB とし、超過時は確認専用のプロセスグループを終了 |
| P2 | npm プラットフォーム別パッケージ内の実行ファイルを直接指定すると GitHub 版と誤判定した | `48fe784` で npm のネイティブ配布パスを認識 |
| P3 | 欠けた利用枠情報や比較料金の型チェック、他 PR との挿入位置の競合 | `1c06252` と `48fe784` で修正 |
| P3 | 予約キャンセルの HTTP テストで、実行開始前の追加指示が 409 でも応答を検査せず完了待ちでタイムアウトした | 実行中になるまで待機し、完了後の last_prompt で追加指示の受理を検証。スケジューラの動作は変更していない |

未報告の消費量を復元することはできない。入力・出力自体が減る場合は従来どおりリセットとみなす。過去の DB の再計算は行わない。CLI 更新通知はモデルカタログ、タスク選択、Completion Gate を変更しない。

## 推奨機能との組み合わせ

`2856ad4` と最新 main に履歴ベースのモデル推奨は含まれない。対象は [PR #29](https://github.com/Kanade147359/codex-gui/pull/29) の `bdb6a34`。他ブランチを変更せず、`git merge-tree --write-tree` の結果を隔離してテストした。

- #29 の推奨・ブラウザテスト、および本変更の CLI・利用量・料金計算テストの計 77 件が成功。種類と依頼文の長さ別に、各 5 件以上の計測済み候補が 2 つ必要。Gate 通過率 90% 以上かつ最高値との差 5 ポイント以内で成功当たりトークン数を比較する。依頼文の長さは難易度の近似に限られる。
- 新モデルは CLI が提示するリストの差分から検出。履歴不足時は同じ公式 CLI の優先順と対応 effort に戻る。候補が空なら推奨なし。外部のモデル一覧ページを取得する仕組みはない。手動選択とカスタム入力を保持することを 390 px と 1,280 px で確認。
- 追加の合成データで、候補ごとの件数が 25 対 4 ではカタログに戻ること、モデル混在・未完了タスクは単一候補の成績から除外されることを確認。再試行した完了タスクの入力 50 + 100、出力 10 + 10 は合計 170。#29 の成績は全ステータスの総消費量とは用途が異なる。
- **P2、#29 のみに該当。** 同じ「Fix the dialog」を各候補 20 回ずつ繰り返すと信頼度が high となった。[当時の改善案](https://github.com/Kanade147359/codex-gui/blob/2f452bcc5661a6098f929b5ea8a2ef99256a6e14/docs/reviews/pr-29-bias.patch) は正規化した冒頭 512 文字と長さで異なる依頼を数え、比較に 5 種類、高信頼度に 20 種類を要求する。全試行の集計は維持する。隔離コピーに適用して追加検証を含む 81 件が成功。#29 本体には未適用。類似文や案件の偏りすべてを識別できるわけではない。

## 検証証跡

- CLI 更新通知・ブラウザ、利用量、料金計算、カタログ、モデル、app-server、再試行、Completion Gate の重点テストが 314 件成功。通信失敗中も手動指定モデル、effort、スレッド ID を維持。並行要求を 1 回に集約し、待機者のキャンセルとサーバー終了を区別した。
- npm の `semver@7.8.5` の `prerelease` と `lt` を比較基準に安定版・alpha・beta・RC・ビルド情報を含む 36 バージョンの全ペアを 3 配布元で検証。3,888 件一致。乱数シード 2856 の 50 履歴 × 50 ターンで、内訳のリセット、欠測、料金未登録モデル、失敗・中断を含む入力と出力の合計が生成時の合計と一致。
- Ruff 0.17.7、Pyright 1.1.414（更新通知・利用量・料金計算）、JavaScript とシェルの構文検証、差分の空白検査が成功。macOS とネイティブ Linux の実機は未検証。Homebrew、npm、WSL の空白を含むパス、standalone のシンボリックリンクをテストした。

### 全体回帰と失敗の切り分け

ブラウザを有効にした全体回帰は **1,158 成功、8 失敗、20 スキップ**。予約テスト修正前の結果であり、後続の個別再実行と区別する。

- サンドボックス内では Context Efficiency 統合テストの 6 件とファイル転送の 1 件が失敗し、実設定のプロファイル検査が 1 件スキップされた。独立した一時領域を使用して外側のサンドボックスなしで同じ 20 件を再実行すると、main と修正後はいずれも 16 成功、次の 4 件のみ失敗した。CLI 自身のサンドボックスとローカルの偽モデルを使用した。
- 残る 1 件は予約テスト。main の隔離コピーで 2 回目の `turn/start` を 400 ms 遅らせ、元の送信結果を調べると 409 を再現した。修正後は同じ遅延で成功し、`tests/test_scheduled_instructions.py` の 44 件も成功した。

| main と修正後で再現したテスト | 実測 |
|---|---|
| `test_real_codex_profile_is_verified_only_when_tools_really_drop` | ツール数の減少は 17 − 12 = 5。期待値は 8 |
| `test_disabling_mcp_servers_and_enabled_tools_reduce_the_tools_the_model_can_reach` | 組み込みツール 12 個。期待値は 8 |
| `test_profile_on_the_real_config_never_adds_tools_and_removes_apps` | 両カタログのサイズが 19,728 バイトで同じ |
| `test_skills_budget_bounds_the_catalog` | 44 スキルの見積もりが約 600 トークン。期待値は 4,000 超 |

上記 4 件は既存の不一致として未解消。期待値は維持した。

### 最新 main と既存 PR

`git ls-remote` で main の先端を確認。公開中の各 PR の head に対し main、レビュー対象、修正後のそれぞれと `git merge-tree --write-tree --name-only` で比較した。作業ツリーへのマージは行っていない。

| PR | 修正後の競合 |
|---|---|
| #2、#6、#13、#14、#28、#29 | なし |
| #19、#26、#27 | なし。今回追加された routes、Dashboard、依存ファイルの競合を解消 |
| #12 | main でも競合する `app/database.py`、`app/task_manager.py`、`static/style.css`、`templates/base.html`。今回追加された `app/routes.py` の競合は解消 |
| #18 | main でも競合する `templates/base.html` のみ |

### 再実行

```bash
CODEX_GUI_BROWSER=1 python -m pytest -q tests/test_{cli_updates,ui_cli_updates_browser,usage,api_usage,efficiency,efficiency_ctx,catalog_and_fs,models,app_server,recovery,completion,completion_approval}.py
CODEX_GUI_BROWSER=1 python -m pytest -q -rfEs --tb=short -o tmp_path_retention_policy=failed
python -m pytest -q tests/test_ctx_e2e.py tests/test_ctx_integration.py
```
