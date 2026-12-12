# タスク一覧のページネーションと性能検証

## 調査・実装

従来のDashboardは2秒ごとに `GET /api/tasks` を呼び出し、`SELECT * FROM tasks`、全タスクの最新turn、依存関係、予約件数を取得していました。レスポンスにはpromptや完了検証結果も含まれ、ブラウザでは全件を保持し、全行のDOMを作り直していました。リポジトリ絞り込みとステータス集計も全件取得後のJavaScript処理でした。ログ・メッセージ履歴は従来から詳細画面で取得しています。

新しい `GET /api/tasks/page` では、SQLで検索・絞り込み・並び替えを行ってから `LIMIT / OFFSET` を適用します。ステータス別件数はSQLの `GROUP BY`、総件数はその合計です。件数・ページ行・関連情報は同じ読み取りトランザクションで取得し、別接続の更新が途中で入っても整合性を保ちます。

一覧用のカラムだけを取得し、最新turn・依存先の最小限の情報・予約件数も現在ページのタスクIDに限定します。prompt、メッセージ履歴、ログ、completion artifacts、実行設定、プロセス情報は取得しません。検索用の入力値はバインドし、`%`、`_`、`\` は文字そのものとして扱います。日時・リポジトリ・ステータス・名前の索引は `IF NOT EXISTS` で追加され、既存DBにも適用できます。同じ日時・名前の行はrowidで順序を確定します。

表示件数は10・30・50件（既定10）。`localStorage.taskPageSize` に保存します。検索・フィルタ・ソート・表示件数の変更で1ページ目に戻ります。リポジトリ選択肢は全タスクのdistinct値から取得します。集計と総件数は現在の検索・フィルタ条件に一致する全件が対象です。空結果は1 / 1ページ、削除でページが範囲外になった場合は最後の有効ページに補正します。追加・削除・状態変化は次の定期更新に反映されます。

ポーリングは取得完了から2秒後に次回を実行します。条件変更時は進行中のリクエストを中断し、世代番号・クエリ一致チェックでも古い応答を除外します。変更のないテーブル行はDOMを再作成しません。通信エラー時は表示中のページを保持し、次回更新で回復します。スマートフォンのTasks / Queue / Logsにも同じページ操作を表示します。Queueの予約本文はその画面を開いた際に現在ページ分だけ取得します。

既存の `GET /api/tasks` は全件を返す契約を維持します。依存先の選択は **After other tasks complete** を選んだ時に必要な全件を取得するため、一覧のページ外のタスクも選択できます。中断タスクの一括再開は、ページ内のIDではなく現在のリポジトリ・検索条件をサーバーに渡して全ページを対象にします。明示的な `task_ids` 指定は従来どおり優先されます。TaskManager内部の全件取得、スケジューラ、Autopilot、依存関係の実行判定、完了判定、セッション継続の処理は変更していません。

## API

`GET /api/tasks/page?page=1&page_size=10&repository=&status=&q=&sort=created_desc`

| 引数 | 既定値・制約 |
| --- | --- |
| `page` | 1以上。総ページ数を超える場合は最後のページに補正 |
| `page_size` | 10（10 / 30 / 50） |
| `repository` | 完全一致。空文字は全リポジトリ |
| `status` | 実行ステータス。空文字は全ステータス |
| `q` | 名前・ID・リポジトリ・ブランチの部分一致、最大200文字。SQLite LIKEのASCII大文字小文字同一視に従う |
| `sort` | `created_desc` / `created_asc` / `name_asc` / `name_desc` / `status` |

応答は `tasks`, `counts`, `total`, `page`, `page_size`, `total_pages`, `repositories`。不正な引数は422。`tasks` は一覧用のフィールドだけを含み、詳細データは `GET /api/tasks/{id}` や既存のlog/scheduled APIから必要時に取得します。

## 性能比較

2026-12-08、変更前 `c70cb89` と本変更を同一ホストで測定。Python 3.14.4 / Chromium headless 159、localhostの一時HTTPサーバー、一時SQLite DBを使用しました。本番DB・稼働中プロセス・実Codexは使用していません。作業ディスクと `/tmp` の空き容量不足のため、今回の一時領域は `/dev/shm` です。

`tests/benchmark_task_pagination.py` が100・1,000・10,000件を生成します。全タスクは完了済み、5リポジトリ、各1turn、約4.2KBのprompt、約2KBの完了検証結果、約1.8KBの追加指示を持ちます。各指標は3回の中央値（レスポンスサイズは非圧縮実測値）、変更後は既定の10件ページです。生データは [変更前](task-pagination-before.json)・[変更後](task-pagination-after.json) に保存しています。

| タスク数 | API応答 ms 前→後 | レスポンス bytes 前→後 | 初期描画 ms 前→後 | Pythonピーク bytes 前→後 | ブラウザheap bytes 前→後 | DOM要素数 前→後 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 41.91 → 4.59 | 1,091,318 → 8,828 | 91.6 → 77.0 | 4,027,629 → 160,037 | 2,359,304 → 1,438,228 | 2,482 → 536 |
| 1,000 | 411.87 → 4.79 | 10,914,819 → 8,841 | 329.3 → 77.8 | 39,223,375 → 157,568 | 10,881,796 → 1,438,236 | 22,282 → 536 |
| 10,000 | 4,105.78 → 5.21 | 109,167,820 → 8,854 | 2,895.7 → 77.5 | 391,257,369 → 156,981 | 95,992,280 → 1,438,288 | 220,282 → 536 |

API応答時間はHTTP取得完了までで、メモリ計測のため `tracemalloc` を有効にしています。Pythonピークは同一プロセス内のAPIサーバーとHTTPクライアントのリクエスト中Python割当ピークで、RSSではありません。ブラウザheapはGC後の `Runtime.getHeapUsage.usedSize`。初期描画はnavigation開始から一覧行生成後の2回目のanimation frameまでです。ブラウザ測定ではaccount/usage等の補助APIを遮断し、一覧に関係する初期表示を比較しました。実データの履歴量、ディスク、ネットワーク、キャッシュ状態により値は変わります。深いページのOFFSET、任意部分一致検索、全件COUNTにはデータ量に応じたDB処理が残ります。独立したEfficiency APIの履歴集計はこの変更の対象外です。

再実行例（隔離DB・一時localhostポートを自動使用）:

```sh
pip install -r requirements-dev.txt playwright
playwright install chromium
python tests/benchmark_task_pagination.py --endpoint /api/tasks/page --output /tmp/task-pagination-after.json
```

変更前は同じ測定スクリプトを変更前のリビジョンで実行し、`--endpoint /api/tasks` を使います。ブラウザはそのリビジョンの実際のDashboardを測定するため、変更後のコードに対して旧APIだけを指定しても変更前の描画時間は再現しません。

## 検証

- DB/API: 10・30・50件の全ページ、全件を対象とする検索・絞り込み・ソート・集計、空結果、削除時のページ補正、追加、再接続、別接続の同時削除、ページ外の依存先、最新turn・予約件数、不正入力、旧APIの全件契約、一括再開の対象範囲をテスト。
- SQLトレースと全件読み取りメソッドの禁止パッチで、一覧取得が `LIMIT` を使い、全タスク・全turn・全依存マップ・メッセージを取得しないことを検証。
- Chromium: 320px / 1280pxで件数変更・前後移動・設定永続化・検索・フィルタ・ソート・定期更新・追加削除・通信エラー回復・遅い応答の除外・DOM維持・横方向のはみ出しを検証。ブラウザの通常一覧リクエストが全件APIを呼ばないことも確認。

実行コマンド:

```sh
pytest -q tests/test_task_pagination.py tests/test_database.py tests/test_api.py
pytest -q
CODEX_GUI_BROWSER=1 pytest -q tests/test_ui_task_pagination_browser.py tests/test_ui_mobile_browser.py tests/test_ui_attachments_browser.py tests/test_autopilot_browser.py
node --check static/app.js
git diff --check
```

最終結果:

| 検証 | 結果 |
| --- | --- |
| 全回帰テスト | **1,006 passed / 38 skipped**、167.90秒 |
| 新規ページネーションChromium E2E | **3 passed**（320px / 1280pxと遅延・障害応答）、33.53秒 |
| 既存Chromium E2E | **15 passed**（320 / 375 / 390 / 430 / 768 / 769 / 1280px、添付、予約、Autopilot等）、57.46秒 |
| JavaScript構文・差分 | `node --check static/app.js`、`node --check tests/ui_page_smoke.js`、`git diff --check` 成功 |

全回帰テストの38件はopt-in等によりskip。実Codex・外部APIの有料統合テストは有効化していません。警告は依存ライブラリのhttpx移行案内と、既存の重複ZIPエントリ検証によるものです。
