# 基本設計書: 自走型AI開発オーケストレーションシステム（producer-desk）

- 対応issue: [#4](https://github.com/nosetech/producer-desk/issues/4)（親issue: [#1](https://github.com/nosetech/producer-desk/issues/1)、前提issue: [#2](https://github.com/nosetech/producer-desk/issues/2) [#3](https://github.com/nosetech/producer-desk/issues/3)）
- 作成日: 2026-08-03
- 前提: [要件定義書](./requirements.md) / [アーキテクチャ設計書](./architecture.md)
- 画面設計: 本書ではワイヤーフレーム等の視覚的な設計は扱わない。Claudeのチャット（デザイン本体はArtifacts）で使うプロンプトを[design-prompt-dashboard.md](./design-prompt-dashboard.md)としてまとめている。

## 1. データモデル・状態遷移設計

### 状態一覧・遷移条件・ラベル操作

| 状態 | ラベル | 付与するアクター | タイミング |
|---|---|---|---|
| 未着手 | `status:todo` | 人間 または AI（issue作成時） | issue作成時 |
| 作業中 | `status:in-progress` | Agent Runner（自己付与） | ディスパッチされ着手した時 |
| 判断待ち | `needs-human-decision` | Agent Runner（自己付与） | 人間の判断が必要と自ら判断した時 |
| レビュー待ち | `status:in-review` | Agent Runner（自己付与） | PRを作成した時 |
| 完了 | `status:closed` | オーケストレータ（自己付与） | issueがクローズされたことをポーリングで検知した時 |

状態ラベルは常に1つのみ付与される（[アーキテクチャ設計書 3章](./architecture.md#3-タスク状態管理)）。

**UI操作による例外遷移（issue #274）**: AIの遷移漏れ等で本来レビュー待ちのissueが判断待ちになっている場合に備え、ダッシュボードの判断待ちカードの「レビュー待ちに変更」ボタンから、人間が `needs-human-decision` → `status:in-review` へ変更できる（[2-3](#2-3-指示出しapi)の`mark-in-review`）。ラベル変更のみで、AIへの指示コメントの投稿・ディスパッチは行わない。

issueのクローズ操作自体（人間による手動クローズ、PRマージに伴う`Closes #<issue番号>`経由の自動クローズいずれも）はproducer-deskの外側で起きるため、`status:closed`はAgent Runnerではなくオーケストレータが付与する。次回ポーリング（[2-2](#2-2-データ取得仕様ポーリング)）で対象issueがクローズ済みであることを検知し、[「冪等な状態遷移フロー」](#冪等な状態遷移フロー)と同じ`transition_label`で他の状態ラベルを`status:closed`に置き換える。

#### 管理対象外issueの扱い

`status:todo` / `status:in-progress` / `needs-human-decision` / `status:in-review` / `status:closed` のいずれも付与されていないissueは、producer-deskの管理対象外として扱う（このシステムが起票していない素のissue、まだ`status:todo`すら付いていない起票直後のissue等）。管理対象外issueは判断待ち一覧・プロジェクト状況のいずれにも表示しない（[2-2](#2-2-データ取得仕様ポーリング)参照。ただし「プロジェクトの並行状況」ウィジェットの状態別件数には`untagged`として計上される。ラベル付け漏れの検知用途、issue #115）。オーケストレータは管理対象外issueに対して`status:closed`を含むいかなる状態ラベルも自動付与しない（管理対象外issueがクローズされても何もしない。対象はあくまで4つの状態ラベルのいずれかが付与済み＝一度でもproducer-deskが着手したissueのみ）。

**人間による明示的な管理対象化（issue #357）**: オーケストレータは管理対象外issueに状態ラベルを自動付与しないが、人間がダッシュボードのプロジェクト別issue一覧（「タグなし」の行・カード）の「todoにする」ボタンから、明示的に`status:todo`を付与して管理対象にすることはできる（[2-3](#2-3-指示出しapi内部api)の`mark-todo`）。対象はOPENで5つの状態ラベルがいずれも無く、`inbox`ラベルも無いissueに限る（inbox項目は上記の昇格フローが正）。ラベル変更のみで、AIへの指示コメントの投稿・ディスパッチは行わない（着手は従来どおり指示で行う）。

過去、この管理対象外という区分が無かったため、「状態ラベルが1つも付いていない」ことを一律「完了」と誤表示していた不具合があった（[issue #45](https://github.com/nosetech/producer-desk/issues/45)）。

**補助ラベル`inbox`（issue #288）**: プロジェクト別issue一覧の「inbox」（バグ・機能アイデアの一行メモ置き場）の項目は、`inbox`ラベル＋種別ラベル（`bug` / `enhancement` / `other` のちょうど1つ）だけを持つGitHub issueとして保存する。`inbox`は上記5状態には**含まれない補助ラベル**で（`labels.py`の`INBOX_LABEL`。`STATUS_LABELS`・排他的ラベルの対象外）、状態遷移図への影響はない。状態ラベルが未付与のため上記の「管理対象外」の扱いが自然に当てはまり、Agent Runnerへは自動ディスパッチされず、判断待ち一覧・最近の活動・状態別件数（`untagged`含む）・並行状況にも混ざらない（`aggregation.is_inbox_issue`が`inbox`付きで状態ラベル無しのissueを判定し、集計から除外する）。「計画する」で計画を承認すると同じissueが昇格する（`inbox`を外して`status:todo`を付与。種別ラベルは残す。ラベル操作は現在のラベルを取得して差分のみ適用する冪等な方式）。

### 冪等な状態遷移フロー

ラベルの付け替えは以下の擬似コードの通り、**現在のラベル一覧を取得してから差分のみ適用**する（PoCで判明した `--remove-label`/`--add-label` の非atomic性への対処、[poc-results.md](https://github.com/nosetech/research-log/blob/main/log/2026/07/autonomous-dev-orchestration/poc-results.md) 1章）。

```python
def transition_label(repo, issue_number, new_label):
    current_labels = gh_api_get_labels(repo, issue_number)
    status_labels = {
        "status:todo", "status:in-progress", "needs-human-decision",
        "status:in-review", "status:closed",
    }

    # 既に目的のラベルが付いていれば何もしない（再実行しても安全）
    if new_label in current_labels:
        return

    # 現在付与されている状態ラベルのみを個別に外す
    for label in current_labels & status_labels:
        gh_api_remove_label(repo, issue_number, label)

    gh_api_add_label(repo, issue_number, new_label)
```

- リトライ時も「現在の状態を見て必要な差分だけ適用する」ため、途中で失敗しても再実行で収束する。

### 自由記述指示によるラベル遷移ルール

ダッシュボードのテキストボックスからの自由記述指示（[2-3](#2-3-指示出しapi内部api)）は、既存issueの状態を問わず送信できる。ラベル遷移は現在の状態によって以下のように分岐する。

| 送信時の現在ラベル | ラベル遷移 | ディスパッチ |
|---|---|---|
| `status:todo` | → `status:in-progress` | 実行中でなければ即時、実行中ならキュー |
| `needs-human-decision` | → `status:in-progress` | 同上 |
| `status:in-progress` | 変更なし（割り込み指示として扱う） | 実行中のためキューに追加 |
| `status:in-review` | → `status:in-progress`（差し戻し・追加指示として扱う） | 実行中でなければ即時、実行中ならキュー |
| `status:closed` | → `status:in-progress`（再着手扱い） | 実行中でなければ即時、実行中ならキュー |

- `status:closed` のissueへの自由記述指示はラベルこそ `status:in-progress` に戻すが、GitHub issue自体のクローズ状態（Open/Closed）は変更しない（issueのクローズ・再オープンはproducer-deskの操作範囲外。[アーキテクチャ設計書](./architecture.md)参照）。再着手させたい場合は、プロデューサーが別途GitHub上でissueをreopenする運用とする。
- `status:in-review` のissueへの自由記述指示（返信）は `status:in-progress` へ即時遷移させる。当初はラベルを変更しない設計だったが、その場合ダッシュボードのレビュー待ち一覧（判定はラベルのみを見る）から返信後もカードが消えず、Agent Runnerが追加対応に着手した後でも「承認」ボタンを押せてしまい、対応中のPRをそのままマージしてしまう不具合があった（issue #95）。承認操作と同様、返信操作でも即座にラベルを更新してカードを一覧から外すことで、この競合を防ぐ。

## 2. オーケストレータ／ダッシュボードAPI設計

### 2-1. 対象リポジトリ一覧の管理

設定ファイル（`config/projects.yaml`）で管理する。

```yaml
projects:
  - repo: nosetech/project-a
    worktree_path: /Users/producer/worktrees/project-a
  - repo: nosetech/project-b
    worktree_path: /Users/producer/worktrees/project-b
```

Agent Runnerのセッション（`--session-id`/`--resume`）はプロジェクトではなくissue単位で管理するため、このファイルには含まれない（`config/sessions.json`。[3-1](#3-1-起動パラメータ)参照）。

- プロジェクト追加時は、このファイルにエントリを追加し、対象リポジトリのworktreeを用意した上でオーケストレータを再起動する（[要件定義書 2-4](./requirements.md#2-4-agent-runnerの起動停止プロジェクト追加時の運用フロー)の「手動起動・停止」＝このファイルへの登録とオーケストレータの認識、と読み替える）。この一連の作業（対象リポジトリへの5つの状態ラベル作成・ベースcloneとworktreeの用意・このファイルへの追記）は`dist/scripts/add_project.sh <owner/repo> <worktree-path> [base-branch] [--projects-config-path=<path>] [--base-clone-root=<path>]`で1コマンドにまとめて行える（issue #128）。`--projects-config-path`・`--base-clone-root`はいずれも省略可能で、省略時は本節既定の`config/projects.yaml`・`~/.producer-desk/repos`が使われる（`--projects-config-path`未指定時は従来通り環境変数`PROJECTS_CONFIG_PATH`もフォールバック先として使える）。このファイルはリリース時にtarball展開先ルートの`scripts/add_project.sh`として同梱される。`bin/start.sh`等（開発用ソースビルドとtarball配布用ビルド済み資産とで実際に処理内容が異なるため`bin/`・`dist/bin/`双方に別内容を持つ）とは異なり、add_project.shは開発環境・配布パッケージのどちらで動かしても処理内容が同一のため、二重管理を避けて`dist/scripts/`配下にのみ配置する。ラベル作成は`gh label create`が未作成のラベルに対する`gh issue edit --add-label`の失敗要因になりやすく見落としやすいため、特にこのツールでの一括対応を推奨する。冪等に実装されているため、既にラベル・worktree・エントリが存在する場合はそれぞれスキップされ、何度実行しても安全。オーケストレータの自動再起動は行わないため、実行完了後は案内に従って手動で再起動すること。詳細は`dist/scripts/add_project.sh`冒頭のコメントを参照。
- トップレベルの`log_retention_days`（プロジェクト単位ではなくファイル全体に1つ、既定値7）で、`logs/orchestrator.log`のローテーション世代数・`logs/<repo>/*.log`（Agent Runner個別実行ログ）の保持日数の両方を制御する（[3-2](#3-2-監視方法)参照。issue #114）。
- トップレベルの`github_token`（任意、issue #218）で、GitHubのトークンをサーバー側の設定ファイルに記載できる。Privateリポジトリを管理対象にするための設定で、設定されている場合オーケストレータは起動時に環境変数`GH_TOKEN`へ反映する（`gh`はこれを`gh auth login`の認証より優先して使う）。そのためオーケストレータが実行する`gh`コマンドと、Agent Runnerの子プロセス（環境変数を継承する）の双方に適用される。同じトークンは添付ファイルのプロキシ取得（[2-4](#2-4-ダッシュボードの画面設計)）にも使う。未設定または空なら`gh`の既存認証にそのまま委ねる。トークンはブラウザ（ダッシュボード）には一切渡さず、`config/projects.yaml`（`.gitignore`対象）にのみ平文で保存される。ログにも出力しない（使用中である旨のみ記録）。
- **タイミング系設定（issue #201）**: 動作に影響する時間系の値は、`log_retention_days`と同様に`config/projects.yaml`のトップレベルキーで変更できる（未指定時は括弧内の既定値、正の数値のみ・不正値は起動時エラー、反映にはオーケストレータの再起動が必要。コメント付きの例は`config/projects.yaml.example`）。オーケストレータ側: `polling_interval_seconds`（300）、`ci_wait_timeout_hours`（6、[3-5](#3-5-ci完了待機中の自動再開issue-173)のCI待機タイムアウト）、`litellm_health_timeout_seconds`（3）、`ollama_bench_timeout_seconds`（300）。ダッシュボード側: `issue_cache_ttl_seconds`（60）、`dashboard_poll_interval_seconds`（30）、`sync_tick_interval_seconds`（30）。ダッシュボード側の値はブラウザから`config/projects.yaml`を直接読めないため、内部API `GET /api/settings`（`/api/state`と同じサーバー、レスポンスは上記3キーを秒単位の数値で返す）で配信し、ダッシュボードのRoute Handler（`/api/settings`）経由で`AppShell`が起動時に1回取得する。取得失敗・不正値の場合は括弧内の既定値で動作する。
- **ポーリングの取得件数・異常通知の設定（issue #360）**: 同じく`config/projects.yaml`のトップレベルキーで変更できる（正の整数のみ・不正値は起動時エラー、反映には再起動が必要）。`poll_closed_issue_limit`（50、[2-2](#2-2-データ取得仕様ポーリング)のClosedのissueの取得件数）、`polling_failure_alert_threshold`（3、[5-2a](#5-2a-ポーリング異常の通知とヘルスチェックissue-279)の連続失敗の通知閾値）。

### 2-2. データ取得仕様（ポーリング）

- **ポーリング間隔**: 既定5分。`config/projects.yaml`の`polling_interval_seconds`で変更できる（再起動後に反映、[2-1](#2-1-対象リポジトリ一覧の管理)のタイミング系設定参照、issue #201）。
- 各対象リポジトリに対し `gh issue list --repo <repo> --state open --json number,title,labels,comments,updatedAt,state,body,createdAt,milestone --limit 1000`（Openの全件）と、同じ`--state closed --limit <poll_closed_issue_limit>`（直近のClosed、既定50）の2回のAPI呼び出しで、issue一覧（Open・Closed双方）とラベル・コメント・更新日時・クローズ状態を取得し、結合する（`github_client.list_issues`、issue #352）。
  - クローズ済みissueを「プロジェクトの並行状況」ウィジェットの状態表示に「完了」として反映するには、クローズ済みissueも取得対象に含める必要がある（[1章「完了」](#状態一覧遷移条件ラベル操作)参照）。`--state open` のみの取得では、issueがクローズされた瞬間に取得結果から消えてしまい、クローズをイベントとして検知できない（[issue #45](https://github.com/nosetech/producer-desk/issues/45)で判明）。
  - Openは判断待ち・レビュー待ちの集計、コメント指示・クローズ検知の対象になるため漏れなく取得する（`gh`が内部でページを辿る。上限`POLL_OPEN_ISSUE_LIMIT`＝1000件に達した場合は黙って切り捨てず警告ログを出す）。Closedは活動ログ表示と、`status:closed`未付与のクローズ済みissueのクローズ検知に必要な直近分に限る（既定50件、`config/projects.yaml`の`poll_closed_issue_limit`で変更可。issue #360）。かつては`--state all --limit 100`で新しい順に100件だけを取得していたため、累計100件を超えるプロジェクトでは古いOpenのissueが一覧・監視から漏れていた（issue #352）。Open・Closedの取得の合間に状態が変わったissueは両方に現れうるため、先に取得したOpen側を採用して重複を除く。どちらかの取得に失敗した場合は例外をそのまま伝播し、部分的な結果は返さない（「issueが消えた」と誤認させないため）。ただし、`stderr`に`connection reset`・`timeout`・`TLS handshake`・HTTP 5xx等を含む一過性の失敗に限り、1秒→2秒の指数バックオフで最大2回までリトライしてから失敗とする（警告ログを出す。認証・権限・404等の恒久的なエラーはリトライしない。issue #360）。
  - 画面のプロジェクト別issue一覧は、この取得とは別に状態タブ単位・50件単位で取得する（本節後述の「プロジェクト別issue一覧の取得」）。
- 取得結果から、以下の処理を行う。
  - **クローズ検知によるラベル遷移**: 取得したissueのうち、`state` が `CLOSED` かつ現在 `status:todo` / `status:in-progress` / `needs-human-decision` / `status:in-review` のいずれかが付与されている（＝producer-deskが管理していた）issueは、[1章「冪等な状態遷移フロー」](#冪等な状態遷移フロー)と同じ`transition_label`で `status:closed` に遷移させる。管理対象外issue（[1章「管理対象外issueの扱い」](#管理対象外issueの扱い)）はクローズされても何もしない。
  - **判断待ち一覧**: `needs-human-decision` ラベル付きissueを横断集約
  - **プロジェクト状況（並行状況ウィジェット）**: プロジェクト（リポジトリ）ごとに、直近更新issueの状態ラベルと状態別のOPEN issue件数（`status:todo` / `status:in-progress` / `needs-human-decision` / `status:in-review` の4ラベルと`untagged`の5種、`status:closed`は含まない）を集計する（`orchestrator/orchestrator/aggregation.py`の`ProjectStatus`、issue #115）。全プロジェクト横断の合計値も`AggregatedState.status_counts`として別途保持する。管理対象外issue（5つの状態ラベルいずれも無し）は直近更新状態の算出対象からは除外するが、状態別件数には`untagged`として計上する（ラベル付け漏れの検知用途。付与ラベルが無い＝完了、という誤った表示をしていた旧・活動ログ（タイムライン）の不具合[issue #45](https://github.com/nosetech/producer-desk/issues/45)の教訓を踏襲）。かつてはこの情報を全プロジェクト横断の時系列「活動ログ（タイムライン）」として提供していたが、issue #121で当該UI（`ActivityEvent`・`ActivityTimeline.tsx`）ごと廃止し、プロジェクト単位の集計（`ProjectStatus`／ダッシュボードの`ProjectStatusRow`）に一本化した。
  - **孤立したin-progress検知**: `status:in-progress` ラベルが付与されたissueは、本来[2-3「プロジェクト単位のディスパッチキュー」](#プロジェクト単位のディスパッチキュー)（`DispatchQueue`）上で実行中または待機中のはずである。しかし`gh issue edit --add-label status:in-progress`等でラベルのみを直接付与した場合（コメント投稿を伴わない操作）、`DispatchQueue.enqueue()`が一度も呼ばれずAgent Runnerが実際には起動しないまま、ダッシュボード上は「着手した」ように見え続ける不整合が発生し得ることが確認された（実例: `nosetech/stock-is#103`、[issue #50](https://github.com/nosetech/producer-desk/issues/50)）。この不整合は運用者側から`ps`やworktreeの更新時刻を手動確認する以外に検知する手段が無かった。そのため`DispatchQueue`に`is_active(repo, issue_number)`（指定issueが現在実行中または待機中かどうかを返す）を追加し、`orchestrator/orchestrator/polling.py`の`poll_once`/`run_polling_loop`から`orchestrator/orchestrator/aggregation.py`の`aggregate()`へ`is_dispatch_active`として注入する。`aggregate()`・`build_project_issues()`は`status:in-progress`のissueについて`is_dispatch_active(repo, number)`が偽で、かつ最新コメントがCI待機マーカー付きでない場合に孤立と判定する（`aggregation._is_orphaned_in_progress`、issue #314。CI待機マーカー判定は`aggregation.latest_ci_wait_pr_number`で、下記`build_in_progress_breakdown`と共通。CI待ちはAgent Runnerが意図的にターンを終えた正常な待機のため、issue一覧でも「停止の可能性」とは扱わない）。`ProjectStatus.is_orphaned`は、そのプロジェクトのOPENなissueに理由不明の孤立issueが1件以上ある場合（`in_progress_breakdown.orphaned > 0`と一致）にTrueとする（従来は直近更新の1件のみで判定していた）。`is_dispatch_active`を渡さない呼び出し（判定不能な文脈）では常に`False`（異常なし）を返し誤検知を避ける。
    - **ダッシュボード表示**: 当初はタイムライン項目のドット色を警告色（`--warn`/`--warn-bg`、ダーク`#ff6a5b`・ライト`#d23a2c`）に切り替え、項目直下に▲アイコン＋「実行中プロセスが見つかりません」の警告ボックスを表示する実装だった（`ActivityTimeline.tsx`、issue #50）。issue #121でのタイムライン廃止に伴い、この警告表示は`ProjectStatusRow`のチップ側（プロジェクトの並行状況ウィジェット）に移設した。`is_orphaned`が真のプロジェクトは、チップ内のリポジトリ名の隣に▲警告アイコン（`--accent-red`、タイトル属性に「作業中ラベルですが、対応するAgent Runnerが実行されていません」の説明文）を表示するのみの最小限のインジケータとし、詳細（どのissueが孤立in-progress状態か）はプロジェクト単位のissue一覧を表示する専用ページ（issue #116、未実装）に譲る方針とした。旧実装にあった「正常時（実行中）」の補足表示（`--accent-blue`系ボックス）は、チップの粒度では対応する項目が無いため廃止した。既存の`--accent-red`/`--accent-red-bg`トークンを使用（ダーク値はClaude Designの`--warn`と完全一致、ライト値はデザインの`#d23a2c`に対し既存トークンが`#d9392a`とわずかに異なるが、視覚的な差異はほぼ無いため既存トークンをそのまま流用した）。
    - **「作業中」件数とキューの整合（issue #272）**: 「作業中」件数はGitHubのラベル由来、キューはオーケストレータのメモリ上の状態で、意味・鮮度が異なる。件数は**ラベル基準のまま**とし、キューが空でも矛盾して見えないよう、`/api/state`の各`project_status`に`in_progress_breakdown`（`{"ci_waiting": n, "orphaned": n}`）を**リクエスト時点**で付与する（`ci_watcher.build_in_progress_breakdown`）。OPENの`status:in-progress`issueのうち`DispatchQueue.is_active`が偽のものを、最新コメントがCI待機マーカー付き（issue #152/#173）なら`ci_waiting`（正常な待機）、それ以外は`orphaned`（孤立）に数える。キュー上のissueはどちらにも数えない。ダッシュボードは`ProjectStatusRow`の「作業中」セルの右に補足ピル（「CI待ち」＝中立色、「実行なし」＝警告色、複数件は「CI待ち 2」、ホバーで理由の説明、Claude Designの`WORK_NOTE`）を表示する。
  - **同一ポーリングサイクル内のラベル遷移の即時反映**: `poll_once`が`on_issues_fetched`（`comment_watcher.py`の`process_new_comments`・`close_watcher.py`の`close_finished_issues`、いずれもGitHub issueへの直接コメント経由の指示検知・issueクローズ検知）を呼び出す際、これらの内部で`transition_label`によりGitHub側のラベルが書き換わることがある。この変更は`on_issues_fetched`呼び出し前に取得済みの`issues_by_repo`スナップショットには反映されないため、そのまま`aggregate()`に渡すと同一サイクルのプロジェクト状況に遷移前の古いラベルとして反映され、次回ポーリング（既定では最大5分後）まで意図した新しい状態が表示されない不具合があった（issue #97）。そのため`poll_once`は`on_issues_fetched`呼び出し後に`issues_by_repo`を`list_issues`で再取得し直し（`status:in-review`のPR番号解決も再実行）、`aggregate()`にはこの最新スナップショットを渡す。これによりポーリング1サイクルあたりのGitHub API呼び出し回数が増える（issue一覧取得が最大2回）が、ダッシュボードの操作反映と同水準の即時性を得るためのトレードオフとして許容する。`on_issues_fetched`を渡さない呼び出し（`server._refresh_store`等、オーケストレータ自身によるラベル遷移が起きない経路）ではこの再取得は行わない。なお、ユーザーがGitHub UI/`gh`コマンドで直接ラベルを編集した場合は、オーケストレータがその変更を能動的に把握できないため、従来通り次回ポーリングでの検知に委ねる（[issue #50](https://github.com/nosetech/producer-desk/issues/50)の設計と同様）。
  - **利用量・リミットモニター**（[要件定義書 3-4](./requirements.md#3-4-コスト制約)参照）: Agent Runnerの実行結果（`claude -p ... --output-format stream-json --verbose`のNDJSON出力から取り出した最後の`"type":"result"`イベント。[3-1](#3-1-起動パラメータ)参照）から`total_cost_usd`・`usage.*`・`modelUsage.*`（モデルごとのinput/outputトークン数・コスト）を取得し、`orchestrator/orchestrator/usage_store.py`でSQLite（`config/usage.db`、.gitignore対象）に記録する。**記録するのはその実行の分だけ**（issue #375）。`--resume`した実行の`modelUsage`・`total_cost_usd`は以前の実行分を含むセッションの累計（Claude Code 2.1.277以降、[公式ドキュメント](https://code.claude.com/docs/en/agent-sdk/cost-tracking#accumulate-costs-across-multiple-calls)）のため、そのままは使わず、1回の実行の全`result`イベントの`model_usage_since_last_result`（直前の`result`以降にそのプロセスが数えた分、`modelUsage`と同じ形）をモデル別に合計して記録する。前回の累計値は保持しない。エラー終了した実行の消費も日次集計に含める（消費が記録されていないエラー行だけを除く。累計を記録しないため、含めないと以降のどの記録にも現れない）。このフィールドはClaude Code CLI内部向け（`@internal`）のため、どの`result`にも無い場合は従来どおり`modelUsage`を記録し、再開した実行では過大になりうる旨を警告ログに出す。修正前に記録した過去データは補正しない（`usage.db`にセッションIDが無く正確に突合できないうえ、ダッシュボードの表示は過去7日分のため）。Anthropicアカウント側が内部管理するセッション5時間枠・週間上限に対する正確な消費率(%)はこの経路では取得できないため、過去7日分の「日単位・モデル別の使用量」を集計して表示する方式に転換した（issue #60）。リミット到達時（`is_error: true`かつ`api_error_status: 429`）は、`result`の自由文から解除予定時刻の記述を正規表現で抽出し、パース失敗時は生の文字列をそのまま保持するフォールバックを用意した。集計結果とリミット到達状況は内部API `GET /api/usage`（[2-2](#2-2-データ取得仕様ポーリング)直下、`/api/state`と同じサーバー）で提供する。issue #59（タスク種別に応じたローカルLLM併用）を見据え、記録スキーマは`model`をモデル名の文字列として保持しており、ローカルLLM分の実データもそのまま同じ経路で記録できる。ダッシュボード側のUI（折れ線グラフ等の表示）実装は別issue（#64）に切り出した。**「日単位」の集計はJST（Asia/Tokyo）基準の日付で行う。** `usage_records.recorded_at`自体はUTCで保存するが（絶対時刻として一意に扱うため変更しない）、`daily_model_usage()`の「本日」判定・日付グルーピングはJSTへ変換してから行う。ダッシュボード側の「本日の使用量」カードが表示する日付も、集計結果の末尾要素に依存せずクライアント側でJST基準の実日付を独立に算出する（`todayJst()`、`Intl.DateTimeFormat`の`Asia/Tokyo`タイムゾーン指定を使用）。UTC基準のままだとJSTで日付が変わってから午前9時になるまでの間、「本日の使用量」が前日のまま表示され続ける不具合があった（issue #71）
- **ダッシュボードへのデータ提供方式**: オーケストレータが最小限のHTTPサーバー（`http.server.ThreadingHTTPServer`、デフォルト `http://127.0.0.1:8787`）で `GET /api/state` を提供する。ポーリングスレッドが集約するたびに最新状態を更新し、リクエスト時点の最新値を `{"decisions": [...], "reviews": [...], "project_status": [...], "status_counts": {...}, "last_polled_at": "..."}` 形式のJSONで返す。`last_polled_at`はオーケストレータが全プロジェクトを最後にポーリングした時刻、`project_status[].fetched_at`は各リポジトリを実際にGitHubから取得した時刻（いずれもISO 8601・UTC、未取得は`null`。issue #197）で、ダッシュボードの「N分前」表示の元になる（ブラウザ側で`GET /api/state`に成功した時刻ではない）。`StateStore`は集約の元になったリポジトリ別issue一覧も内部的に保持するが、APIレスポンスには含めない。`project_status[].queue`（issue #233）は、そのプロジェクトのディスパッチキューの状態`{"running": {"number", "title", "label"} | null, "waiting": [{"number", "title", "label"}, ...]}`（待機はFIFO順、同一issueが重複して並びうる）で、ポーリング周期より速く変化するため集計時ではなく**リクエスト時点**の`DispatchQueue.snapshot(repo)`に、`StateStore`が保持するissue一覧から番号で引いたタイトル・状態ラベルを付与して返す（`aggregation.build_project_queue`）。issueが一覧に無い（クローズ済み・取得失敗）場合は`title`・`label`とも`null`（番号のみ）、状態ラベル未付与のissueは`label`のみ`null`。各エントリはさらに`kind`（`"issue"`＝自走タスク / `"plan"`＝AI計画ジョブ）・`plan_job_id`・`inbox_issue_number`・`plan_revising`を持つ（issue #335）。キューは`DispatchQueue.snapshot(repo, include_plans=True)`から組み立て、計画ジョブも実際のFIFO順で`running`/`waiting`に含める。計画ジョブのエントリは`number`が負の内部番号（表示には使わない）、`title`が依頼文の1行目、`label`が`null`、`inbox_issue_number`がinbox由来なら元のinbox番号（新規タスク由来は`null`）、`plan_revising`が既に計画（直前の結果）を持つ修正指示のジョブなら真（ダッシュボードはinbox由来でこれが真のときだけ、ピン留めしたツールチップに「計画を開く」を出す）。キュー待ち中に破棄された（`PlanJobStore`に無い）計画ジョブは実行されずに捨てられるため`waiting`から除き、実行中に解決できない場合は空き枠にならないよう`kind: "plan"`・`title: null`のエントリとして返す。[2-3](#2-3-指示出しapi内部api)の指示出し（POST）も同じサーバーに追加する想定
- **指示出し操作直後の同期更新**: [2-3](#2-3-指示出しapi内部api)の`POST /api/projects/{repo}/issues/{issue_number}/instruct`・`POST /api/projects/{repo}/issues`がGitHub側の変更（ラベル・コメント・PRマージ等）に成功した直後、レスポンスを返す前に本節のポーリング1回分（`orchestrator/orchestrator/polling.py`の`poll_once`）を同期的に実行し、その結果でこのキャッシュを更新する。上記5分間隔の背景ポーリングだけに頼ると、ダッシュボードが操作直後に`GET /api/state`を再取得しても最大5分間は古いスナップショットが返り続け、操作対象のissueがまだ一覧に残っているように見えて二重操作できてしまう不具合があった（issue #70）。この同期更新自体が失敗しても、既に成功している指示操作のレスポンスは成功のまま返し、最新化は次回の背景ポーリングに委ねる。

- **プロジェクト別issue一覧の取得（issue #116）**: `GET /api/projects/{repo}/issues`（`/api/state`と同じサーバー、新規issue作成の`POST`と同一パス・別メソッド）。ダッシュボードのissue一覧画面（`/projects/{owner}/{name}`）向けに、対象リポジトリのissueを**状態タブ単位・最大50件ずつ**返す（issue #352。下記「状態タブ単位のページ取得」参照）。各issueは`{"number", "title", "label", "state", "comments_count", "updated_at", "is_orphaned", "milestone", "tags"}`（issue #303: `milestone`はマイルストーンのタイトルで未設定は`null`、`tags`は状態ラベル5種を除いたその他のラベル名の配列。ダッシュボードはこれらを行・カードに表示し、マイルストーン/タグによるフィルタ（複数選択、OR/ANDトグル。ANDでは選択条件をすべて満たすissueのみ）を提供する）。初回（カーソルなし）のレスポンスには`open_milestones`（オープン中マイルストーンのタイトル配列、issue #308）と`labels`（変更UIの選択肢となるラベル名の配列。状態ラベル5種を除く。`gh label list`で取得、issue #305）も含める。`gh issue list`の`milestone`は状態（open/closed）を持たないため`gh api repos/{repo}/milestones?state=open --paginate`で別途取得する。フィルタのマイルストーン選択肢は`open_milestones`に含まれるものだけにする（クローズ済みマイルストーンは選択肢に出さない。行・カードのマイルストーンチップは従来どおりissueに付いた名前をそのまま表示する）。この取得に失敗した場合はissue一覧を502にせず`open_milestones: null`（`labels`の取得失敗時は`labels: null`。その場合ダッシュボードはマイルストーン・ラベルの変更UIを無効にする）を返し、ダッシュボードは絞り込まず従来どおり全マイルストーンを選択肢にする。プロジェクト単位の再取得（`POST /api/projects/{repo}/refresh`）のレスポンスにも同じ`open_milestones`・`labels`を含める。詳細画面を開く操作は低頻度のため`StateStore`にはキャッシュせず、リクエスト都度`list_issue_page`を呼ぶ。`label`は表示に採用する状態ラベル（OPENで状態ラベル無しは`null`＝タグなし、クローズ済みで状態ラベル無しは`status:closed`）。`is_orphaned`は`/api/state`の`project_status`と同じ孤立in-progress判定（`aggregation._is_orphaned_in_progress`）をissue単位で適用した結果。未登録リポジトリは404、`gh`の失敗は502。
  - **状態タブ単位のページ取得（issue #352）**: クエリ`status`（`status:todo` / `status:in-progress` / `needs-human-decision` / `status:in-review` / `untagged`（Openで状態ラベル未付与） / `status:closed` / `open`（「すべて」で完了を表示しない） / `all`（「すべて」で完了も表示）。既定`open`）、`sort`（`desc`＝更新が新しい順・既定 / `asc`）、`limit`（既定50、50超は50に丸める）、`cursor`（前ページの`next_cursor`）を受け取り、`{"repo", "status", "sort", "issues": [...], "next_cursor", "has_more", "counts": {各statusキー: 全件数}}`を返す。`inbox` / `open_milestones` / `labels`は初回（カーソルなし）のみ含め、`meta=0`を指定すると初回でも省略する（ダッシュボードはこれらを`POST .../refresh`から得るため`meta=0`で呼ぶ）。不正な`status`・`sort`・`limit`は400。
    - 取得は`github_client.list_issue_page`が`gh api graphql`のGitHub検索（`search(type: ISSUE)`）で行う。各タブの条件は検索クエリで表す（例: 状態ラベルは`label:"status:todo"`、`untagged`は`is:open`かつ5つの状態ラベルと`inbox`を除外、`status:closed`は`is:closed`かつ`status:closed`以外の状態ラベルと`inbox`を除外、`open`は`is:open -label:"status:closed" -label:inbox`、`all`は`-label:inbox`）。並び順は検索の`sort:updated-desc` / `sort:updated-asc`で**サーバー側で決めてから**ページングし（取得済み分だけをクライアントで並べ替えると追加分との順序が崩れるため）、`pageInfo { hasNextPage endCursor }`を`has_more` / `next_cursor`として返す。各タブの全件数は同じクエリ内で各条件の`issueCount`を別名で取得する（1回のAPI呼び出し）。コメントは一覧で使う最新1件（CI待ち・孤立判定用）のみ取得し、件数は`comments { totalCount }`を`comments_count`に使う。
    - 検索ではラベルの優先順位（`STATUS_LABEL_PRIORITY`）やOR条件を表現できないため、状態ラベルが複数共存する異常なissueは複数のタブに現れうる。Openのまま`status:closed`が残るissue、状態ラベル付きでも`inbox`ラベルが残るissueのうち「タグなし・完了・すべて」の条件に当たるものは一覧から外れる（通常の運用では生じない）。GitHub検索のインデックス反映には通常数秒程度の遅れがあるため、ラベル変更直後の一覧が一時的に古いことがある（次回の定期更新で解消する）。
    - ダッシュボードは状態タブ（未着手・作業中・判断待ち・レビュー待ち・タグなし・完了・すべて）を切り替えたとき、**そのタブのキャッシュがなければ**先頭の50件を取得し、あれば再取得しない（キャッシュ単位はプロジェクト×状態×並び順、`dashboard/src/lib/issueCache.ts`）。`has_more`のとき一覧の下に「さらに読み込む（残り N 件）」ボタンを出し、押すと`next_cursor`で最大50件を追加取得して末尾に追加する（取得中はボタンを無効化して「読み込み中…」、失敗時はボタンの下にエラーを出し、ボタンから再試行できる）。フッターは未取得分があれば「50 / 93 件を表示」のように取得済み件数と全件数を示す。タブのバッジは`counts`の全件数を表示する。「停止の可能性」は`POST .../refresh`の`issues`（Openの全件）から`is_orphaned`のものを抽出して表示する。デザインはArtifactsの`feature/issue-352-load-more`。
    - **マイルストーン/タグのフィルタは取得済みのissueだけを対象にする**（サーバー側の検索条件にはしない）。未取得分があるときは、フッターを「12 件を表示（取得済み 50 / 93 件）」とし「· 取得済みの issue のみ絞り込み中」と注記する。取得済みのissueに一致するものが無い場合も「さらに読み込む」から続きを取得できる。
- **単一issueの本文・コメント取得（issue #231）**: `GET /api/projects/{repo}/issues/{issue_number}`。プロジェクト別issue一覧の「返信する」で開く返信UIに、対象issueのコメントを引用表示するためのAPI。issue一覧（`comments_count`のみ）に全件分のコメント全文・本文を載せるとレスポンスが肥大化するため、「返信する」押下時にオンデマンドで取得する。`gh issue view <n> --json body,comments,author,url,createdAt`（`github_client.get_issue_detail`）を呼び、`{"repo", "number", "body", "author", "created_at", "url", "comments": [{"body", "createdAt", "author", "url"}]}`を返す（`comments`は`gh issue list --json comments`と同形式の`IssueComment`、`body`がnullの場合は空文字）。ダッシュボードは直近コメントを引用表示し、コメントが複数ある場合は引用欄ヘッダーの↑（古い）・↓（新しい）ボタンと「n / N件目」表示で過去のコメントへ切り替えられる（issue #245。先頭・末尾で該当ボタンは無効、1件以下では非表示、返信を開き直すと末尾に戻る）。コメントが0件（主に`status:todo`）の場合はissue本文を同じ引用UIで「issue本文」ラベル付きで表示する。取得に失敗しても返信UIは引用なしで開き、エラーはトースト表示する。未登録リポジトリは404、`gh`の失敗は502。
- **プロジェクト単位・全体の再取得（issue #197）**:
  - `POST /api/projects/{repo}/refresh`: 当該リポジトリ1件分のみ`polling.fetch_project_issues`（`poll_once`と共通の取得ロジック。`gh issue list`＋`status:in-review`のPR番号解決）で取得し、`StateStore.replace_repo`で当該リポジトリ分のissueと取得時刻（`fetched_at`）だけ差し替えて再集約する（他プロジェクトは前回ポーリング値のまま、`last_polled_at`も変更しない）。`{"repo", "fetched_at", "issues": [...(GET .../issuesの`issues`要素と同形式。ポーリングと同じOpen全件＋直近Closed)], "inbox", "open_milestones", "labels", "state": {...(GET /api/stateと同形式)}}`を返す。未登録リポジトリは404、`gh`の失敗は502（`StateStore`は前回値のまま維持）。全プロジェクトを走査する`poll_once`より軽い。
  - `POST /api/refresh`: 全プロジェクトを対象に`poll_once`を1回同期実行して`StateStore`を更新し、`GET /api/state`と同形式を返す（`gh`の失敗は502）。ダッシュボード画面の全体再取得ボタン向け。
  - ダッシュボードのissue一覧画面は、再取得ボタン・30秒間隔の定期更新・（キャッシュなし／TTL超過時の）初期表示とプロジェクト切替のいずれも`POST /api/projects/{repo}/refresh`を使い、完了後に`GET /api/state`を再取得する。これによりラベル別件数・タブの未完了件数・更新時刻・inbox・停止の可能性が同時に最新化され食い違わない。一覧そのものは同時に`GET .../issues`（状態タブ単位、issue #352）で表示中のタブだけを先頭から取り直し（「さらに読み込む」で増やした件数に届くまでページを辿る）、他のタブのキャッシュは破棄して次に開いたときに取り直す。
  - **ダッシュボード側のクライアントキャッシュ（issue #198）**: 上記のオーケストレータ側が「`StateStore`にはキャッシュせず都度取得」である点は変えず、ダッシュボード（`AppShell`が`useRef`で保持、ロジックは`dashboard/src/lib/issueCache.ts`）がリポジトリごとの`{tabs（状態×並び順ごとの取得済みissue・next_cursor・has_more）, counts, orphans, inbox, openMilestones, repoLabels, fetchedAt}`を持つ（issue #352で状態タブ単位に変更）。初期表示・プロジェクト切替時、TTL（`ISSUE_CACHE_TTL_MS`＝60秒）以内なら取得せずキャッシュを即時表示（スケルトンなし）、TTL超過ならキャッシュを即時表示しつつバックグラウンド（`silent`）で再取得して差し替え（stale-while-revalidate）、キャッシュなしなら従来通りスケルトン表示で取得する。取得成功のたびに（30秒ポーリング・手動再取得含む）キャッシュを更新する。**手動再取得（再取得ボタン）は常にキャッシュを無視して取得する**。指示操作・承認・新規issue作成が成功した場合は`refreshAfterAction`で全リポジトリ分のキャッシュを破棄する（操作元が対象リポジトリを特定できないため保守的に全件破棄、#70と同趣旨）。表示中のissue一覧はこの破棄を検知して（`issueCacheEpoch`）即座に取り直す（issue #352）。バックグラウンド再取得の失敗はキャッシュ表示を残して握りつぶす。

### 2-3. 指示出しAPI（内部API）

ダッシュボード（Next.js）とオーケストレータ間の内部APIは以下の通り。既存issueへの指示（承認・自由記述）と、新規タスク（新規issue）の作成の2系統を持つ。

#### 既存issueへの指示

```
POST /api/projects/{repo}/issues/{issue_number}/instruct
Content-Type: application/json

{
  "action": "approve" | "instruct",
  "message": "string（省略時はaction種別に応じた定型文を使用）",
  "attachments": [{"name": "string", "mimeType": "string", "dataBase64": "string"}]
}
```

- `attachments`（任意、`instruct`のみ、issue #301）: 画像・動画の添付。指定すると`gh issue comment --attach`で添付付きのコメントとして投稿し、添付が1件以上あれば`message`は空でもよい。形式・上限・Agent Runnerへの受け渡しは[2-4の「ダッシュボードからの画像・動画添付」](#ダッシュボードからの画像動画添付issue-301)を参照。

- `approve`: 定型文「承認します。進めてください。」をissueにコメント投稿する。想定対象は `needs-human-decision` のissue。ただしダッシュボードの判断待ちカードからは「承認」ボタンを削除したため（issue #325、運用上使われていなかった）、UIからこの経路で呼ばれることはない。APIとしては互換性のため存続し、主な利用者は下記のレビュー待ち（`status:in-review`）の承認（PRマージ）である。
- `approve`（対象issueが`status:in-review`の場合）: 上記のコメント投稿・ディスパッチの経路には乗らず、紐づくPRのsquash merge（`gh pr merge --squash`）のみを行う特別処理となる（issue #58、`orchestrator/orchestrator/instruct.py`の`handle_instruct`）。マージ成功後は`gh issue close`でissueを明示的にクローズする（PR本文の`Closes #`によるGitHubの自動クローズは、そのPRがリポジトリの**デフォルトブランチ**にマージされた場合のみ発動する仕様であり、本プロジェクトのワークフロー（[開発ワークフロー](../CLAUDE.md)、PRは`develop`にマージ）では発動しないため、明示的なクローズを行わないとissueが開いたまま残る不具合が実際に発生した）。issueクローズに続けて、ラベルも`status:in-review`から`status:closed`へ即時遷移させる（`transition_label`）。これを省き背景ポーリング（`close_watcher.py`、5分間隔）でのラベル更新のみに委ねると、承認直後の[2-2「指示出し操作直後の同期更新」](#2-2-データ取得仕様ポーリング)時点ではまだ`status:in-review`のままのため、レビュー待ち一覧の判定（ラベルのみを見る）からカードが即座には消えない不具合になる（issue #70フォローアップ）。ラベル遷移に続けて、マージ済みPRのheadブランチ（`feature/*`）も`gh api -X DELETE repos/{repo}/git/refs/heads/{branch}`で削除する（issue #72）。ブランチ削除はマージ・issueクローズ成功後の後始末に過ぎないため、`gh pr merge --squash --delete-branch`のようにマージと同一コマンドには含めず分離したステップとし、削除の失敗（保護ブランチ設定・既に削除済み等）は握りつぶしてログ出力のみに留める（マージ・issueクローズが既に成功している以上、承認レスポンスとしては成功を返す。`--delete-branch`を同一コマンドに含めた場合、ブランチ削除だけの失敗でコマンド全体が非0終了扱いとなり後続の`close_issue`が実行されなくなる、というissue #58と同種の不具合を再発させるリスクがあるため）。
  - **対応PRの解決方法（issue #206）**: 対象リポジトリのOPEN PR一覧（`gh pr list --repo {repo} --state open --json number,title,url,isDraft,headRefName,baseRefName,body,closingIssuesReferences`）から、**issueをcloseする意図の「対応PR」だけ**を候補とする（`github_client.list_linked_prs`）。対応PRの判定条件は、(a) GraphQLの`closingIssuesReferences`に当該issueが含まれる、または (b) PR本文に`Closes|Fixes|Resolves #<issue番号>`（直後が数字でない。`#770`等の誤マッチ回避。大文字小文字不問）が含まれる、のいずれか。(b)の本文検索は、issue番号の直後に日本語が続く記法（`#77で`等）でGitHub側の参照解析が効かないCJK境界問題（issue #82）の補完を兼ねる。`Closes`等を伴わない単なる`#<issue番号>`への言及（`Refs #N`・後続の修正PR・フォローアップPR）のみのPR、およびマージ済み・クローズ済みPRは候補に含めない（従来の「timelineの`cross-referenced`の最後の1件を採用」「`updatedAt`最新を採用」は廃止）。
    - **候補数ごとの挙動**: 候補が**ちょうど1件**ならそのPRを自動で対象とする（`IssueSummary.pr_number`にセット、`github_client.resolve_pr_number`も同条件）。**0件**なら承認は`ReviewMergeError`（502、「対応PRが見つかりません」）。**2件以上**なら自動マージせず、承認リクエストは409・`code: "pr_selection_required"`・`pr_candidates`（候補一覧）を返し、ユーザーにマージするPRを選択させる。ダッシュボードのレビュー待ちカードのPRリンクチップ（[2-4](#2-4-ダッシュボードの画面設計)）は`pr_number`が特定できた場合のみ表示する。`IssueSummary.pr_candidates`（`number`/`title`/`url`/`is_draft`/`head_ref_name`/`base_ref_name`）は`status:in-review`のissueについて常に候補一覧を保持する。また、`needs-human-decision`（判断待ち）のissueについても同じ`list_linked_prs`で候補を解決し、判断待ちカードにPRリンク（候補1件）・「PR候補 N件」チップ（複数）を表示する（issue #270）。判断待ちではPR未作成が通常のため、候補0件のときは「PR未特定」も含め何も表示しない。判断待ちカードにはマージ操作は無く、リンク表示のみ。候補が1件でもDraftの場合の自動マージ可否は設けない（`gh pr merge`自体がDraft PRのマージを拒否し、その場合は502になるため）。
    - **ユーザー選択の再検証**: 承認リクエスト`POST /api/projects/{owner}/{name}/issues/{number}/instruct`の`action: "approve"`は任意の`prNumber`（整数）を受け付ける。指定された場合、承認時点の候補を再取得し、`prNumber`が含まれなければ400でマージしない（古い画面・なりすましによる誤マージ防止）。含まれればそのPRのみをマージ・クローズ・ブランチ削除対象とする。`prNumber`未指定で候補が複数の場合は上記409。ダッシュボードのレビュー待ちカード（`ReviewCard`）は、候補1件なら従来の確認ダイアログ、複数なら「マージするPRを選択」ダイアログ（候補をラジオ選択。タイトル・#番号・head→base・Draftバッジ・GitHubリンクを表示し、未選択の間は「マージして承認」を無効化）、0件なら「対応PRが見つかりません」の空状態（承認不可、GitHubのPR一覧リンク付き）を表示する。Draft PRを選択した場合は承認を妨げず警告バナーのみ表示する（`gh pr merge`がDraftを拒否するため失敗しうる旨を伝える）。承認時に409 `pr_selection_required`を受けた場合は、返された最新の候補で同じ選択UIを開き直す。カード上のPRチップは、一意なら`PR #N`リンク、複数なら「PR候補 N件」、0件なら「PR未特定」（いずれもリンクなし）を表示する。デザインはClaude Design `ProducerDesk.dc.html`（issue #206）。
    - **既知の注意点（issue参照自体が皆無なケース）**: `AGENT_RUNNER_PR_INSTRUCTION`（PR作成時の指示）の「PR本文にissue参照を含める」指示はAgent Runnerの自己申告に委ねる運用のため、指示自体が守られずPR本文にissue番号への言及が一切含まれないケースが実例で発生した（issue #144、issue #136 / PR #143）。この場合cross-reference方式・OPEN PR本文検索のどちらでも救えない。そのため`agent_runner.run_agent_runner`の正常終了処理側（[3章](#3-agent-runner連携設計)）に、issue #78のラベル遷移漏れ検知と同様の決定的フォールバックを追加している。正常終了時点でissueが`status:in-review`に到達しているにもかかわらず`resolve_pr_number`が`None`を返す場合、Agent Runnerセッション終了時点のworktreeのカレントブランチ（`git -C {worktree_path} rev-parse --abbrev-ref HEAD`）をheadとするOPEN PRを`gh pr list --head {branch} --state open`で検索し（`github_client.find_open_pr_by_branch`）、1件に特定できればそのPR本文へ`Closes #<issue番号>`を追記する（`github_client.append_pr_issue_reference`、本文は上書きではなく既存本文への追記）。これによりGitHub側のcross-referenceイベントが新たに生成され、以降のポーリングでは通常の解決経路でも解決できるようになる。ブランチからも一意にPRを特定できない場合はログ警告に留め、`needs-human-decision`への強制遷移は行わない（PR自体は既に作成されておりissueの状態遷移自体は正しく、PRリンク表示のみが欠けるにとどまるため）。
  - **削除対象ブランチの制約**: 削除するのはPRのhead（マージされる側の`feature/*`ブランチ）であり、マージ先の`develop`が誤って削除されることはない。ただし同一ブランチから複数のPRが作られている場合（通常のAgent Runner運用では発生しない想定）、削除すると他のPRが壊れる可能性がある点は既知の制約として残る。
  - **ローカルworktreeの同期**: 上記のブランチ削除はGitHub側（リモート）のみに対する操作であり、そのままではAgent Runner実行用のローカルgit worktree（[2-1](#2-1-対象リポジトリ一覧の管理)の`worktree_path`）が削除済みブランチをチェックアウトしたまま残ってしまう（issue #80）。そのためブランチ削除が成功した場合に限り、`orchestrator/orchestrator/worktree.py`の`sync_worktree_after_branch_delete`を呼び出し、対象worktreeを`git fetch origin develop` → `git checkout --detach origin/develop`（**ブランチ名`develop`ではなくdetached HEAD**で最新の内容に合わせる） → 削除済みブランチの`git branch -D`の順に同期する。detached HEADにしているのは、Agent Runner用worktreeとオーケストレータ自身のソースディレクトリが同一リポジトリのlinked worktreeであり、オーケストレータ側が常時`develop`ブランチをチェックアウト済みのため、Agent Runner用worktree側で`develop`という**ブランチ名**をチェックアウトしようとするとgitの「同じブランチを複数worktreeで同時チェックアウトできない」制約に必ず抵触して失敗するためである（issue #88、当初`git checkout develop`としていたところ本番環境で常に失敗することが判明し修正）。`fetch`・`checkout`が失敗する場合（ネットワーク不調・未コミットの変更が残っている等）はそれ以降の処理を行わずログ警告のみに留め、この処理自体の失敗は承認レスポンスの成功に影響しない（ブランチ削除失敗時と同様の握りつぶし方針）。また、[2-3「プロジェクト単位のディスパッチキュー」](#プロジェクト単位のディスパッチキュー)の`DispatchQueue.is_running(repo)`が真の間（＝同一プロジェクトの別issueでAgent Runnerが実行中の間）は、実行中セッションの作業ディレクトリを横から書き換えないようこの同期処理自体をスキップする。
- `instruct`: ダッシュボードのテキストボックスから入力した**自由記述のメッセージ**をコメント投稿する。issueの状態を問わず送信可能（作業中issueへの割り込み指示を含む）。
- `approve`/`instruct` はいずれも、[1章「自由記述指示によるラベル遷移ルール」](#自由記述指示によるラベル遷移ルール)に従ってラベルを更新した上で、[3章](#3-agent-runner連携設計)のAgent Runnerディスパッチを行う（対象プロジェクトが実行中でなければ即時、実行中ならプロジェクト単位のキューに追加し実行完了後に処理）。上記の`status:in-review`での`approve`はこの限りではない。
- 却下（差し戻し）操作は設けない。判断待ちのissueに対して人間が取れる操作は「自由記述での指示」（返信）のみとする（API上は`approve`も受け付けるが、ダッシュボードの判断待ちカードからは呼ばない。issue #325）。方針を変えたい場合も、却下という専用アクションではなく自由記述（`instruct`）でその旨を伝える（issue #55の設計検討で、`reject`は`instruct`と同様コメント投稿する点は同じで、ディスパッチせずAgent Runnerを起こさないだけの違いしかなく、UI上の区別も誤操作の元になるため廃止）。

#### 新規タスク（新規issue）の作成

```
POST /api/projects/{repo}/issues
Content-Type: application/json

{
  "title": "string",
  "prompt": "string",
  "dispatch": "immediate" | "queued",
  "attachments": [{"name": "string", "mimeType": "string", "dataBase64": "string"}]
}
```

- `attachments`（任意、issue #301）: 画像・動画の添付。`gh issue create --attach`でissue本文に直接添付する（`gh issue create`が`--attach`に対応していない場合と、inbox項目の昇格（`issueNumber`指定）では、issueの作成・更新後、ディスパッチの前に添付付きのコメントを1件投稿する）。詳細は[2-4の「ダッシュボードからの画像・動画添付」](#ダッシュボードからの画像動画添付issue-301)を参照。

- `gh issue create` 相当のAPIでissueを作成し、`status:todo` ラベルを付与する。issue本文には `prompt` をそのまま格納する。
- `dispatch: "immediate"`: 作成直後に上記「既存issueへの指示」の `instruct` と同じ扱いで即時ディスパッチ（またはプロジェクトが実行中ならキュー）する。
- `dispatch: "queued"`: `status:todo` のまま登録するだけでディスパッチしない。後日、ダッシュボードから当該issueに `instruct` を送ることで着手させる。

#### AIによる計画作成（issue計画生成API、issue #287・#299）

新規タスク作成・inboxの「計画する」で「AIに計画してもらう」を選んだとき、「やりたいこと」からissueのタイトル・本文（計画）をAIに作成させる。**この時点ではissueを作らない**。承認後の登録は既存の `POST /api/projects/{repo}/issues`（上記「新規タスクの作成」、`status:todo`付与・`immediate`/`queued`選択。inbox由来は`issueNumber`付きで昇格）をそのまま使い、成功したら計画ジョブを`DELETE`で削除する。

**バックグラウンド実行（issue #299）**: 計画は「依頼」として投入するだけで、実行はオーケストレータ側のキューで非同期に処理する。パネルを閉じる・リロードする・ブラウザを閉じても結果は失われない。完了・失敗は[Slackに通知](#5-2-メッセージフォーマット)する。

- 計画ジョブの永続化: ローカルJSONファイル（`config/plan_jobs.json`、`PLAN_JOBS_PATH`で上書き可、.gitignore対象。`orchestrator/plan_jobs.py`の`PlanJobStore`）。GitHubが正のデータストアという方針のうえで、issue未作成の一時データだけを保持する。項目は`id`・`repo`・`request`・`model`・`inboxIssueNumber`（任意）・`status`（`queued` / `running` / `succeeded` / `failed`）・`result{title, body}`・`error{code, message}`・`history`（修正指示の履歴）・`pendingInstruction`・`version`・作成/更新日時。
- 保持期間: **承認（issue登録）または破棄されるまで**保持する（時間経過での自動削除はしない）。inbox由来のジョブは、ポーリングの結果対象のinbox項目がOPENなinboxでなくなった時点（クローズ・昇格）で、完了済み（`succeeded`/`failed`）のものを破棄する。実行中のジョブは完了するまで残し、完了後の次回ポーリングで破棄する。新規タスク由来（`inboxIssueNumber`なし）は承認・破棄まで残る。
- 再起動: `queued`/`running`のまま残ったジョブは、起動時に`failed`（`code=interrupted`、再試行可）にする。
- API（いずれも`ORCHESTRATOR_READ_ONLY=1`では`POST`/`PATCH`/`DELETE`が403。`GET`は可）:
  - `POST /api/projects/{repo}/issue-plans`: リクエスト `{ "request": string, "model"?: string, "inboxIssueNumber"?: int }`。ジョブを登録して`202 { "id", "status": "queued" }`を即時返す（完了を待たない）。`model`は`claude_code` / `litellm:<alias>`（省略時はプロジェクトの既定の実行手段）。入力不正は400、未登録リポジトリは404。
  - `GET /api/projects/{repo}/issue-plans`: `{ "jobs": [...] }`。各ジョブは上記項目に加え`queuePosition`（キュー待ちの順位、1始まり。待機中でなければnull）を持つ。inbox一覧の状態表示は`inboxIssueNumber`で突き合わせる。
  - `GET /api/projects/{repo}/issue-plans/{id}`: 個別取得（404: 存在しない）。
  - `PATCH /api/projects/{repo}/issue-plans/{id}`: `{ "title", "body" }`。確認画面での直接編集の保存（AIは呼ばない）。`succeeded`のほか、修正に失敗して直前の計画が残っている`failed`も保存でき、保存すると確認待ちへ戻る（「直前の計画に戻る」）。直前の計画が無い`failed`・実行中は409。
  - `POST /api/projects/{repo}/issue-plans/{id}/revise`: `{ "instruction": string, "model"?: string }`。確認待ち（`succeeded`）の計画に修正指示を投入し、`202`で即時返す（バックグラウンドで再生成。実行中も直前の`result`は残り、成功で置き換わる。何度でも繰り返せる）。それ以外の状態は409。
  - `POST /api/projects/{repo}/issue-plans/{id}/retry`: 失敗（`failed`）のジョブを再試行する（修正の失敗は直前の計画＋最後の修正指示で、初回の失敗は依頼内容から再実行。それ以外は409）。
  - `DELETE /api/projects/{repo}/issue-plans/{id}`: 破棄（または承認後の削除）。
  - 失敗種別（`error.code`）: `parse`（出力からタイトル・本文を取り出せない）/ `timeout`（600秒）/ `limit`（利用リミット）/ `failed`（その他）/ `interrupted`（再起動による中断）。
- Slack通知: ジョブが`succeeded`または`failed`になった時点（修正指示による再生成も同様）で1回だけ通知する（`slack_notifier.PlanNotifier`。プロジェクト名・依頼内容の要約・結果（失敗は種別つき）・ダッシュボードへの導線（環境変数`DASHBOARD_URL`があればそのURL）を含む）。Webhook未設定・送信失敗は計画の結果に影響させない。読み取り専用モードでは通知しない。
- 実行: `claude -p --output-format json --permission-mode plan`を、プロジェクトのworktreeを`cwd`にワンショット実行する。`--dangerously-skip-permissions`は使わず、`--disallowedTools Edit Write NotebookEdit Bash`で変更系ツールを禁止する（コード変更・ラベル操作・コメント投稿は行わせない）。実行前にworktreeを`origin/develop`最新のdetached HEADへ合わせる（未コミットの変更がある場合・fetch失敗時は触らずに続行）。
- 出力の解析: JSON出力の`result`から計画を取り出す。バックグラウンド作業が別のターンを起こすと`result`には最後のターンの回答しか入らないため、取り出せなければ`earlier_results`（それ以前の回答の配列、古い順。Claude Code 2.1.353以降、[公式ドキュメント](https://code.claude.com/docs/en/headless#read-answers-when-background-work-starts-another-turn)）を新しい順に1件ずつ解析する（issue #376）。`earlier_results`が無い出力は`result`のみで判定する。終了コードが非0の場合の利用リミット判定は`result`のみを見る。
- キュー: 計画生成も[プロジェクト単位のディスパッチキュー](#プロジェクト単位のディスパッチキュー)に積み、自走タスクと順番に処理する（同一プロジェクトへの同時実行はしない）。ジョブは負のissue番号でキューに積まれ、`DispatchQueue.snapshot()`の既定の呼び出しでは`running`/`waiting`（実issueのみ）には含めず、`planning` / `plan_waiting`で件数を返す（処理状態チェック・`queuePosition`等の既存の利用箇所はこの既定動作のまま）。`GET /api/state`の`project_status[].queue`だけは`include_plans=True`で計画ジョブも含めて組み立て、`PlanRunner.job_id_for(job_number)`でジョブ番号から計画ジョブを引いて表示用のエントリにする（issue #335、[2-2](#2-2-データ取得仕様ポーリング)）。`issue_plan.PlanRunner`はキューに積むだけで呼び出し元を待たせず、キューのワーカーが`run_job`で実行して結果を`PlanJobStore`へ書き込む。キュー待ち中に破棄されたジョブは実行しない。将来worktreeを動的に作成して並行化する際はここを差し替える。
- 進捗: ダッシュボードはジョブ一覧（`GET .../issue-plans`）のポーリングで、`status`と`queuePosition`から「キュー待ち（◯番目）」「計画中」「確認待ち」「失敗」を表示する（`/api/progress`は使わない）。
- プロンプト: 出力形式（`{"title","body"}`のJSONをコードブロックで1つ）と調査の指示はプロンプト設定の`plan_issue_instruction`（[3-6](#3-6-agent-runnerプロンプト設定管理issue-149)）で編集・リセットできる。必須トークンは`"title"` / `"body"`、使えるプレースホルダは`{repo}` / `{user_name}`（`{issue_number}`は未作成のため不可）。修正指示時も同じプロンプトを使い、現在の計画と修正指示をユーザーメッセージとして渡す。
- 画面: 新規タスク作成パネルの「自分で書く / AIに計画してもらう」切替、計画確認（タイトル・本文の直接編集、AIへの修正指示、「承認して登録」「やり直す」「キャンセル」）。依頼後はパネルを閉じてよく、inbox一覧の各項目に計画の状態バッジ（キュー待ち/計画中/確認待ち/失敗）と、確認待ち・失敗の計画を開く導線を持つ。新規タスク由来の未承認計画は、新規作成パネルを開いたときに一覧で復元する。デザインは[design-prompt-dashboard-diff-plan-issue.md](./design-prompt-dashboard-diff-plan-issue.md)（#287）と[design-prompt-dashboard-diff-plan-background.md](./design-prompt-dashboard-diff-plan-background.md)（#299）参照。

#### 共通仕様

- 認証は[6-2](#6-2-ネットワークアクセスの認証設計)の通りアプリレベルの追加認証は行わず、ネットワーク境界（MVPでは同一LAN内アクセスであること）に委ねる。
- 内部的な処理は `gh api repos/{repo}/issues/{issue_number}/comments` へのPOST（または新規issueの場合は `gh api repos/{repo}/issues`）として実装する（[アーキテクチャ設計書 4章](./architecture.md#4-ダッシュボードオーケストレーション)の案A）。
- 直接GitHub issue上にコメントされた指示（ダッシュボード経由でない指示）は、次回ポーリング（最大5分後）でオーケストレータが検知し、同様にディスパッチする。検知は「オーケストレータ起動後に増えたコメント」のみを対象とし、起動時点で既に付いていたコメントは既知として扱う（再起動のたびに過去のコメント履歴を再処理しないため）。
- ただし対象issueがクローズ済み（`status:closed`）の場合は、新規コメントを検知してもディスパッチしない。クローズ済みissueへの指示（再着手）はダッシュボードの指示APIによる明示的な操作でのみ受け付ける。これを設けないと、PRマージに伴うissueクローズと同時に投稿した説明コメント（作業再開の意図がないもの）を指示と誤検知し、Agent Runnerを不要に再起動させてしまう（issue #45・#51）。
- 同様に、対象issueが[「管理対象外issueの扱い」](#管理対象外issueの扱い)で定義する5つの状態ラベル（`status:todo`等の`labels.STATUS_LABELS`）のいずれも付与されていない場合も、新規コメントを検知してもディスパッチしない。この5ラベルが無いissueは設計ドキュメントの議論用issue等、producer-deskが起票・着手していない管理対象外issueであり、コメントされただけで意図せず`status:in-progress`へ遷移しAgent Runnerが起動する事態を防ぐ（issue #150）。ダッシュボードの指示API（`instruct`/`approve`）は、この呼び出し元となるUI（判断待ち・レビュー待ち一覧）自体が状態ラベル付きissueしか表示しないため、通常この経路には乗らない。

#### プロジェクト単位のディスパッチキュー

- オーケストレータはプロジェクトごとに実行中フラグ（ロック）を持つ。
- `instruct`（`approve`含む）または `dispatch: "immediate"` の新規issue作成のリクエストが届いた際、対象プロジェクトが実行中でなければ[3章](#3-agent-runner連携設計)のディスパッチを即座に行う。
- 実行中であれば、そのメッセージ（issue番号・コメント本文）をプロジェクトごとのFIFOキューに追加する。実行中の `claude -p` プロセスが終了次第、キューの先頭のメッセージで次のディスパッチを `--resume` 付きで行う。複数メッセージが溜まっている場合は1つずつ順に処理する。
- `DispatchQueue.is_running(repo)`（プロジェクト単位の実行中判定）に加え、`DispatchQueue.is_active(repo, issue_number)`でissue単位の実行中・待機中判定ができる（[2-2「孤立したin-progress検知」](#2-2-データ取得仕様ポーリング)、issue #50）。
- `DispatchQueue.snapshot(repo)`（issue #233）は、ロック配下で実行中のissue番号（`running`、無ければ`None`）と待機中のissue番号リスト（`waiting`、FIFO順・同一issueの重複あり）を`QueueSnapshot`として返す。メッセージ本文は含めない。既定では計画生成ジョブ（負の番号）を除き、`include_plans=True`のときは計画生成ジョブも含めた実際のFIFO順で返す（issue #335。`project_status[].queue`のみがこちらを使う）。`GET /api/state`の`project_status[].queue`（[2-2](#2-2-データ取得仕様ポーリング)）とダッシュボードのプロジェクトチップのキュー表示（`ProjectQueue`）の元データになる。

#### 処理状態チェック・再実行API（issue #215）

指示がオーケストレータ停止・ポーリング取りこぼし・Agent Runner異常終了等で処理されなかった場合に、issueへ指示を書き直さずに復旧するためのAPI。ディスパッチキューと既知コメントIDはメモリ上のみで永続化しない（再起動時の古い指示の一斉再開リスクを避けるため）。取りこぼしは本APIによる診断・再実行で救済する。

**`GET /api/projects/{repo}/issues/{issue_number}/dispatch-status`（診断）**

- レスポンス: `state` / `label` / `redispatchable` / `pending_message` / `pending_comment_id` / `pending_comment_author` / `pending_comment_created_at` / `pending_comment_url` / `detail`。`pending_comment_*`は再実行確認UIで指示コメントの投稿者・時刻・GitHubリンクを表示するための項目。
- `state`の判定（上から順）:
  - `not_managed`: 状態ラベルが無い、またはクローズ済み。再実行不可。
  - `running` / `queued`: `DispatchQueue.is_active`が真（`is_current`が真なら`running`、それ以外は`queued`）。再実行不可。
  - `orphaned_in_progress`: `status:in-progress`だが実行中・待機中でない。未処理指示があれば再実行可。
  - `not_dispatched`: 未処理の指示コメントがある。再実行可。
  - `completed`: 未処理の指示コメントが無い。再実行不可（`detail`は「未処理の指示コメントがありません」）。
- 「最後の未処理指示」は、最後の区切りコメント（本文が`Agent Runner実行結果:` / `:warning:` / `:arrows_counterclockwise:` / 再実行記録`:repeat: ダッシュボードから再実行しました`で始まるもの）より後に付いたコメントの最後の1件。ダッシュボード経由の指示は`post_comment`が`BOT_COMMENT_MARKER`を付与するため、マーカーの有無では直接コメントと区別できず、マーカーの有無は問わない（表示時はマーカーを除去する）。区切りコメントが無い場合は全コメントが候補。コメントが1件も無い場合は検知しない（issue本文は指示として扱わない）。候補は指示ではないコメントの可能性があるため、UIで文面を表示して確認させる。

**`POST /api/projects/{repo}/issues/{issue_number}/redispatch`（再実行）**

- `instruct`の`action`拡張ではなく独立したエンドポイントとする（コメントを投稿しない副作用の違い、`handle_instruct`の分岐肥大化の回避のため）。リクエストボディは任意（`progressId`のみ）。
- 診断で特定した最後の未処理指示を、issueへ新規コメントを投稿せずにそのままディスパッチキューへ投入する。ラベル整合・キュー投入は`instruct`と共通の`apply_instruction`を用いる。実行後、再実行した事実のみをbotマーカー付きコメントで記録する（指示として再検知されない）。
- 二重実行防止: 実行中・待機中は409。issue単位の`InstructInFlightLocks`も`instruct`と共有し、処理中は409。
- 未処理指示が無い場合は422（`未処理の指示コメントがありません`）、管理対象外issueは400、対象issueが見つからない場合は404。

**`POST /api/projects/{repo}/issues/{issue_number}/mark-in-review`（判断待ち→レビュー待ちへの変更、issue #274）**

- 判断待ち（`needs-human-decision`）のissueを`status:in-review`へ変更する。AIの遷移漏れによる誤遷移を人間がUIから直すための保険で、`transition_label`で冪等にラベルだけを付け替える（コメント投稿・ディスパッチなし）。リクエストボディは任意（`progressId`のみ。`on_stage`は`remove` / `add`）。
- 現在のラベルが`needs-human-decision`でない場合は409。未登録リポジトリは404。issue単位の`InstructInFlightLocks`を`instruct`と共有し、処理中は409。`ORCHESTRATOR_READ_ONLY=1`では他の書き込み系APIと同様に403。
- ダッシュボードの判断待ちカードの「レビュー待ちに変更」ボタン（確認ダイアログ付き）から呼ばれる。デザインは[design-prompt-dashboard-diff-relabel.md](./design-prompt-dashboard-diff-relabel.md)参照。

**`POST /api/projects/{repo}/issues/{issue_number}/mark-todo`（タグなしissueへの`status:todo`付与、issue #357）**

- 管理対象外（[1章「管理対象外issueの扱い」](#管理対象外issueの扱い)）のissueに`status:todo`を付与する。`transition_label`で冪等にラベルだけを付与する（コメント投稿・ディスパッチなし）。リクエストボディは任意（`progressId`のみ。`on_stage`は`add`）。応答は`200 {"label": "status:todo"}`で、成功後は`StateStore`を同期更新する。
- 判定はキャッシュ済み一覧ではなく、`gh issue view`で取得した現在のラベル・状態で行う。OPENで5つの状態ラベル（`labels.STATUS_LABELS`）がいずれも無く、`inbox`ラベルも無い場合のみ許可し、既に状態ラベルがある（付け替えはしない）・クローズ済み・inbox項目の場合は409。未登録リポジトリは404、`gh`の失敗は502。issue単位の`InstructInFlightLocks`を`instruct`と共有し、処理中は409。`ORCHESTRATOR_READ_ONLY=1`では403。
- ダッシュボードのプロジェクト別issue一覧で、タグなし（OPENで状態ラベル無し）の行・カードの「todoにする」ボタン（確認ダイアログ付き）から呼ばれる。成功後は一覧を再取得する。デザインは`feature/issue-357-mark-todo`（[design-prompt-dashboard-diff-mark-todo.md](./design-prompt-dashboard-diff-mark-todo.md)）。

**`POST /api/projects/{repo}/issues/{issue_number}/limit-wait/cancel`（利用リミット待ちの自動再開の取り消し、issue #331）**

- 最新コメントが利用リミット待ちマーカー付きの判断待ちissueに、取り消しコメント（`<!-- producer-desk:limit-wait-cancel -->`、`BOT_COMMENT_MARKER`付きのためcomment_watcherの再ディスパッチ対象にならない）を投稿する。ラベルは変えず、ディスパッチもしない。最新コメントがマーカーでなくなるため、`limit_watcher`の自動再開対象から外れる（[3-5-1](#3-5-1-利用リミット解除時の自動再開issue-331)）。
- リクエストボディは任意（`progressId`のみ。`on_stage`は`comment`）。応答は`200 {"cancelled": true}`。利用リミット待ちでない（マーカーの後にコメントがある・判断待ちでない・クローズ済み）場合は409。未登録リポジトリは404、対象issueが見つからない場合は404、`gh`の失敗は502。issue単位の`InstructInFlightLocks`を`instruct`と共有し、処理中は409。`ORCHESTRATOR_READ_ONLY=1`では403。

**inbox API（issue #288）**

- `POST /api/projects/{repo}/inbox`: inbox項目を作成する。ボディは`{"title"（必須）, "body"（任意）, "kind"（`bug`/`enhancement`/`other`、必須）}`。`create_issue`＋`inbox`ラベル＋種別ラベル1つを付与し、状態ラベルは付けずディスパッチもしない。種別が3つ以外・titleが空は400、対象リポジトリに`inbox`/種別ラベルが無い場合は作成前に`gh label create`で補う（`github_client.ensure_labels`）。応答は`201 {"issue_number": n}`。
- `PATCH /api/projects/{repo}/inbox/{issue_number}`: タイトル・本文・種別の編集。種別変更時は旧種別ラベルを外して新種別ラベルを付与する（冪等）。`inbox`ラベルが無いissue（通常のissue）は409で拒否する。
- `PATCH /api/projects/{repo}/issues/meta`（issue #305）: issue一覧上でのマイルストーン・ラベルの一括変更。リクエストは`{"issues": [番号...], "milestone": {"mode": "keep" | "set" | "clear", "value": "マイルストーン名（setのみ）"}, "add_labels": [...], "remove_labels": [...]}`。ラベルは追加/削除の差分指定で、issueごとに現在のラベルを取得して差分のみ`gh issue edit`で適用する（冪等）。検証はすべて書き込み前に行い、次は400で拒否する: 状態ラベル（`status:*`・`needs-human-decision`）を含む、存在しないラベル・マイルストーン（GitHub側には作成しない。マイルストーンはオープン中のものだけ）、追加と削除に同じラベルを指定、変更内容なし、`issues`が空または100件超。未登録リポジトリは404、読み取り専用モード（`ORCHESTRATOR_READ_ONLY=1`）は403、検証用の`gh`取得の失敗は502。issueごとに実行して部分失敗を許容し、レスポンスは常に200で`{"succeeded": [番号...], "failed": [{"number", "error"}]}`。更新後は`StateStore`を再取得する。ダッシュボードはこのAPIをバックグラウンドジョブとして呼ぶ（[5-3](#5-3-ダッシュボードからの指示出し操作の内部処理フロー)「排他制御の粒度と並行操作」参照、issue #364）。応答時間は対象件数にほぼ比例し（issueごとに`gh`を2回実行するため、1件あたり1〜2秒が目安）、ダッシュボードのプロキシはNode.jsの`fetch`既定のタイムアウト（応答ヘッダーまで300秒）で打ち切るため、上限の100件に近い一括変更で`gh`が遅い場合は失敗表示になりうる（ラベル操作は冪等なので再試行してよい）。マイルストーン・ラベル自体の作成・削除・名称変更は対象外（GitHubで行う）。デザインは`feature/issue-305-bulk-edit-meta`（[design-prompt-dashboard-diff-bulk-edit-meta.md](./design-prompt-dashboard-diff-bulk-edit-meta.md)）。
- `DELETE /api/projects/{repo}/inbox/{issue_number}`: `not planned`でクローズする（`state_reason: not_planned`）。`inbox`ラベルが無いissueは409。
- 昇格: `POST /api/projects/{repo}/issues`（[#287の承認時登録](#2-3-指示出しapi内部api)）のボディに`issueNumber`を渡すと、新規作成せず、そのinbox項目のタイトル・本文を更新→`inbox`除去→`status:todo`付与（`immediate`ならさらにディスパッチ）を行う（`instruct.handle_create_issue`の`existing_issue_number`）。`inbox`ラベルが無いissue番号は400。
- 上記3つの書き込みAPIは`ORCHESTRATOR_READ_ONLY=1`では403。一覧は`GET /api/projects/{repo}/issues`・`POST .../refresh`の応答の`inbox`配列（OPENなinbox項目、`{number, title, kind, body, created_at}`、登録日時の新しい順）で取得し、通常の`issues`にはinbox項目を含めない。`GET /api/state`の`project_status[].inbox`にも同じ配列を載せる。`kind`は付与された種別ラベルから導出し、0個・複数なら`other`。

### 2-4. ダッシュボードの画面設計

視覚的な画面設計（レイアウト、ワイヤーフレーム、スタイル）は本書では扱わず、Claudeのチャットへの指示プロンプトとして[design-prompt-dashboard.md](./design-prompt-dashboard.md)にまとめている。画面はダッシュボードとプロジェクト別issue一覧の2つで、サイドバー（モバイルはボトムナビ）で切り替える（issue #116、[design-prompt-dashboard-diff-issues-page.md](./design-prompt-dashboard-diff-issues-page.md)）。表示すべきデータ項目・操作は[2-2](#2-2-データ取得仕様ポーリング)・[2-3](#2-3-指示出しapi内部api)の仕様に準拠する。

- **inbox（issue #288）**: プロジェクト別issue一覧の上部に、破線枠の「inbox」セクション（件数バッジ・折りたたみ可）を置く。1行の登録フォーム（種別3択＋一言メモ＋任意の補足＋追加）、登録日時の新しい順の項目一覧（種別バッジ・タイトル・issue番号・登録日時）、項目ごとの「計画する」（新規タスク作成の「AIに計画してもらう」をその項目を入力元にして開く。承認すると新規作成ではなく昇格）・「編集」（インライン）・「削除」（確認ダイアログ付き、`not planned`でクローズ）、空状態・処理中・エラー表示を持つ。デザインは[design-prompt-dashboard-diff-inbox.md](./design-prompt-dashboard-diff-inbox.md)参照。展開中のinbox項目はキーボードのカーソル移動（`j` / `k`）の対象に含まれ、`Enter`で「計画する」を押せる（issue #339、[issue一覧画面のキーボードショートカット](#issue一覧画面のキーボードショートカットissue-322)参照）。

#### issue一覧画面のキーボードショートカット（issue #322）

画面遷移ショートカット`d` / `i` / `p` / `s`（issue #251、全画面共通）に加え、プロジェクト別issue一覧画面の中では次のキーで操作できる。キーの対応表は`ISSUE_LIST_SHORTCUTS`（`dashboard/src/lib/shortcuts.ts`）に1か所で定義し、画面下部のショートカットガイドもこの表から作る。

| 対象 | キー | 動作 |
|---|---|---|
| プロジェクト（上部のタブ） | `h` / `l` | 左／右のプロジェクトへ切り替える（`/projects/<repo>`へ遷移。端で止まり、反対側へ回り込まない） |
| inbox・issue一覧 | `j` / `k` | カーソル（フォーカス行）を1つ下／上へ移す。押しっぱなしで連続移動する。未選択のときは`j`で先頭、`k`で末尾から始まり、端で止まる。inbox項目（展開中のみ。折りたたみ中は除く）→ issue一覧の行を1本の並びとして移動する（issue #339） |
| inbox・issue一覧 | `Enter` | カーソル行の主な操作を実行する（issue #339）。issueの行は「返信する」（引用の取得中は何もしない）、inbox項目は「計画する」。inbox項目が計画を依頼中・計画ジョブあり（「計画を開く」等）・編集中のときは何もしない |
| issue一覧 | `x` | カーソル行の行頭チェックボックスの選択（一括変更用、issue #305）を切り替える |
| issue一覧 | `Esc` | issueの選択をすべて解除する（一括変更バーの「解除」と同じ） |
| 状態フィルタ | `Shift`+`h` / `Shift`+`l` | 表示中のフィルタボタンの並びで左／右のフィルタを選ぶ（端で止まる） |

- **カーソルとチェックボックスの選択は別物**として扱う。カーソルはissue番号で持ち（inboxとissueは同じリポジトリのissue番号なので重複しない）、移動順は`cursorOrder`（inbox項目を`sortInbox`の順 → issue一覧の表示順、inbox折りたたみ中はissue一覧のみ）で作る。再取得・絞り込み・inboxの折りたたみで行が表示から消えたときは、直前の表示順で後ろにあった最も近い行（無ければ前の行）へ寄せ、どちらも無ければ未選択に戻す。カーソル行が画面外なら`scrollIntoView({ block: "nearest" })`で見える位置までスクロールする。プロジェクト切替でページがマウントし直されるため、カーソル・選択・フィルタは初期化される。
- **無効になる条件**: 文字入力中（INPUT/TEXTAREA/SELECT/contentEditable）、IME変換中、Ctrl/Meta/Alt付き、処理済みイベント、モーダル・ポップオーバー（`role="dialog"` / `aria-modal="true"`。個別編集・一括変更・MetaFilterのドロップダウンを含む）表示中、返信・新規作成のバー（ComposerBar）表示中。`Enter`は、これらに加えてボタン・リンク等の操作できる要素（`BUTTON` / `A` / `SUMMARY`・`role="button"`等）にフォーカスがあるときも反応せず、ブラウザ本来の動作（フォーカス中の要素を押す）を優先する。押しっぱなし（repeat）・Shift付きの`Enter`も反応しない。`Esc`はこれらが開いているとき、選択解除ではなくそちらの「閉じる」を優先する。`H` / `L`以外はShift付きでは反応しない（Shift付きのキーは画面遷移ショートカット側では無視されるため衝突しない）。
- **`Enter`の実装**: 押せる主操作ボタン（issue行の「返信する」、inbox行の「計画する」）に`data-shortcut-enter`を付け、カーソル行（`data-cursor-target`）の中で表示中かつ無効でない目印付きボタンを`click()`する。表示条件・無効状態の判定はボタン側だけに持ち、ショートカット側で二重に持たない。
- **表示**: カーソル行（PCの行・モバイルのカード・inbox行）を強調表示し`aria-current`を付ける。タブ・フィルタボタンには`aria-keyshortcuts`を付ける。PC表示では画面下部にショートカットガイドを`kbd`で表示し、モバイル表示（ボトムナビ表示幅）では表示しない。デザインは[design-prompt-dashboard-diff-keyboard-shortcuts.md](./design-prompt-dashboard-diff-keyboard-shortcuts.md)・[design-prompt-dashboard-diff-inbox-shortcuts.md](./design-prompt-dashboard-diff-inbox-shortcuts.md)（inbox・`Enter`、issue #339）参照。

#### コメント添付ファイル（画像・動画）の表示（issue #218）

UI変更のレビュー用に、Agent Runnerは`gh issue comment <n> --attach <file>`（`gh` v2.99.0以降）で実装結果のスクリーンショット・録画をissueコメントへ添付できる。指示はプロンプト設定の`attachment_instruction`（[3-6](#3-6-agent-runnerプロンプト設定管理issue-149)）で与える。

- **添付の仕様**: `--attach`で付けられるのは画像（png/jpg/jpeg/gif/svg）と動画（mp4/mov/webm）のみ、1回50ファイルまで。サイズ上限は画像・GIF 10MB、動画10MB（無料プラン）/100MB（有料プラン）。コメント本文には、画像は`![name](https://github.com/user-attachments/assets/<uuid>)`、動画はURL単独の行が追記される。
- **方針**: 静止画で足りる（状態の比較・表示崩れの確認）場合はスクリーンショットにし、動画はアニメーション・ホバー・状態遷移・複数画面にまたがる操作など、動きを見せないと判断できない場合に限る。動画を作る場合の方式は、Playwrightの`recordVideo`（`.webm`）のみとする（mp4/GIF変換・`gif_creator`・`screencapture -v`は採用しない）。録画にはPlaywright専用のffmpegが必要（`npx playwright-core install ffmpeg`）。録画・撮影は書き込み系ボタンを押さない読み取り専用の操作で行い、秘匿情報が映り込んでいないことを確認してから添付する。
- **ダッシュボードでの表示**: `splitAttachments`（`dashboard/src/lib/comment.ts`）が本文を、添付行（画像`![alt](url)`・動画（単独行の`user-attachments/assets/<uuid>`のURL、または`<video src>`）・ファイル`user-attachments/files/<id>/<name>`）とそれ以外のMarkdown区間に分割する（コードブロック内は対象外）。`CommentBody`は添付行を`<img>`/`<video controls>`/リンクとして描画し、Markdown区間は`react-markdown` + `remark-gfm`で描画する（`#`見出し・テーブル・リンク・引用・チェックボックス（表示のみ）・太字/斜体・水平線に対応。生HTMLは無効、リンクは`http(s)`のみ`target="_blank" rel="noreferrer"`、添付以外の外部画像は描画せず文字列のまま）。コメント表示モーダル（`CommentViewer`）と返信欄の引用（`ComposerBar`）で見える。カードの要約表示は、添付の行を除いて末尾に「[画像1件・動画1件]」のように件数を付ける。
- **Privateリポジトリ対応**: `user-attachments`のURLは、リポジトリがPublicか、閲覧者のブラウザがGitHubにログイン済みでないと直接読み込めない。また`body_html`の署名付きURLは約5分で失効するため保存して使えない。そこでダッシュボードは常にプロキシ経由で取得する。ブラウザ → ダッシュボード`GET /api/attachment?url=<添付URL>` → オーケストレータ`GET /api/attachment?url=<添付URL>` → GitHub、の順で中継し、オーケストレータがトークンで認証する。トークンは起動時に、`config/projects.yaml`の`github_token`（[2-1](#2-1-対象リポジトリ一覧の管理)）→ 環境変数`GH_TOKEN` → `GITHUB_TOKEN` → `gh auth token`の出力、の優先順で解決する（issue #268。ログには解決経路のみ記録し値は出さない）。どれも得られない場合は警告ログを出し、404時のログにも「トークン未設定または閲覧権限なし」と明記する。ダッシュボードは添付画像の読み込みに失敗した場合、壊れた画像ではなく「添付画像を読み込めません」と原因・元のGitHubリンクを示すプレースホルダを表示する。GitHubは署名付きURLへ302でリダイレクトするため、リダイレクトは自前で辿り、トークンは最初の`github.com`へのリクエストにのみ付与する（S3等の署名付きURLへ引き継ぐと拒否されるため）。動画のシークのため`Range`ヘッダを中継し、本文はバッファせずストリームで返す。
  - **SSRF対策**: プロキシ対象は`https://github.com/user-attachments/(assets/<uuid>|files/<id>/<name>)`の形式に限定し、リダイレクト先も`githubusercontent.com`/`amazonaws.com`/`github.com`配下のhttpsに限定する。
  - 取得失敗時はGitHubのステータス（権限が無い・存在しない場合は404）をそのまま返す。
- **実行ホストの前提**: `gh`がv2.99.0以上であること。満たさない場合、オーケストレータは起動時にログへ警告する。

#### ダッシュボードからの画像・動画添付（issue #301）

返信欄（`instruct`）と新規タスク作成の手動入力（`POST /api/projects/{repo}/issues`）から、画像・動画を添付して送れる。添付はGitHubの`user-attachments`として残るため、投稿後は上記の`CommentBody`・ライトボックスでそのまま表示される。

- **対応形式**: 画像 png/jpg/jpeg/gif、動画 mp4/mov/webm。いずれも`gh --attach`で付けられる形式である。svgも`gh`では付けられるが、スクリプトを埋め込める（XSS）ため除外する。pdf/txt/zip等は、GitHubに`user-attachments`へアップロードする公開APIが無いため扱わない。
- **上限**: 1ファイル10MB（画像・動画とも。無料プランの動画上限に合わせる）、1回10ファイル、合計50MB。値は`orchestrator/orchestrator/media_uploads.py`と`dashboard/src/lib/mediaAttach.ts`の定数にまとめ、両者を一致させる。
- **ダッシュボード**: 添付ボタン（複数選択）・テキストエリアへのドラッグ&ドロップ・クリップボードからの貼り付け（スクリーンショット）で選ぶ。形式 → 1ファイルのサイズ → 件数 → 合計の順にクライアント側でも検証し、弾いたファイルは理由を表示してトレイに入れない。添付が1件以上あれば、返信は本文が空でも送信できる（新規作成はタイトル・指示内容が従来どおり必須）。計画モードには添付を付けない。デザインは[design-prompt-dashboard-diff-media-attach.md](./design-prompt-dashboard-diff-media-attach.md)。
- **送信方式**: オーケストレータは標準ライブラリの`http.server`で動きmultipartのパーサを持たないため、添付はbase64にしてJSONの`attachments: [{name, mimeType, dataBase64}]`として既存のAPIに載せる。Next.jsのroute（App Router）は本文を`request.text()`でそのまま中継し、ボディサイズの上限は無い。送信は他の操作と同じくバックグラウンドのジョブとして行い、ジョブの段階の先頭に「添付をアップロード」が加わる（オーケストレータが添付を受信・保存した時点で`attach`を通知する）。失敗時の「再試行」は同じ添付をそのまま再送する。
- **検証（オーケストレータ）**: 形式は拡張子とマジックバイトの両方で確かめ、対応形式でないもの・中身が拡張子と一致しないもの・base64として不正なもの・上限を超えるものは400で拒否する。リクエスト全体は`Content-Length`で判定し、添付付きリクエスト用の上限（合計上限のbase64換算＋1MB）を超えたら413を返す。`gh`がv2.99.0未満（起動時の`gh --version`で判定）の場合、添付付きのリクエストは400で拒否する（テキストだけの送信は従来どおり動く）。読み取り専用モード（`ORCHESTRATOR_READ_ONLY=1`）では他の書き込み系APIと同様に403。
- **一時保存**: `gh --attach`に渡し、Agent Runnerに読ませるため、worktreeの外の`config/media_uploads/<owner>__<name>/<issue番号>/<uuid>.<ext>`（`.gitignore`対象。環境変数`MEDIA_UPLOADS_DIR`で変更可、新規作成はissue番号確定前のためリクエストごとの`new-<uuid>/`）に保存する。ファイル名はサーバ側で採番し、クライアントのファイル名はパスに使わない。
- **GitHubへの投稿**: 返信は`gh issue comment <n> --repo <repo> --body-file - --attach <file>...`で投稿し、本文には`post_comment`と同じく`BOT_COMMENT_MARKER`を付ける（comment_watcherの二重検知防止）。新規作成は`gh issue create --attach`でissue本文に直接添付する（一部の添付だけ失敗した場合もissueは作成済みのため、二重作成を避けてそのissueを使う）。
- **Agent Runnerへの受け渡し**: Privateリポジトリの`user-attachments`のURLは認証が無いと取得できないため、ディスパッチキューに渡すメッセージの末尾にだけ「添付ファイル（Readツールで確認できます）:」と`- <元ファイル名> → <絶対パス>`の一覧を追記し、AIにローカルのファイルを読ませる。GitHubのコメント本文には入れない。
- **後片付け**: 正本はGitHubの`user-attachments`にあるため、ローカルのファイルは一時ファイルとして扱う。ディスパッチした場合はAgent Runnerの実行が終わったら（成否を問わず）メッセージに追記したパスを削除する。ディスパッチしなかった場合（「あとで着手」・投稿の失敗）はリクエストの処理後すぐに削除する。異常終了などで残ったファイルは、オーケストレータの起動時に7日を過ぎたものだけ削除する。
  - 「あとで着手（todo）」で登録したissueは、後から着手させる時点ではローカルのファイルが残っていない。AIはissue本文の`user-attachments`のURLしか参照できないため、Privateリポジトリでは画像を確認できない（既知の制約）。

### 2-5. 返信欄の定型文管理（issue #323）

既存issueへの返信（`ComposerBar`の返信モード）で、よく使う指示文を定型文として登録し、選んでカーソル位置に挿入できるようにする。定型文は全プロジェクト共通の固定文で、プレースホルダ（`{repo}`等）は扱わない（必要になれば別issue）。新規タスク作成の指示欄は対象外。

- **保存形式**: `config/snippets.yaml`（`.gitignore`対象）。`snippets:`配下に`{id, title, body}`の配列を保持し、配列順を表示順とする。`id`はオーケストレータが採番する（12桁の16進数）。パスは環境変数`ORCHESTRATOR_SNIPPETS_PATH`で上書きでき、`bin/dev_instance.sh`は`.dev-run/snippets.yaml`を使う。独自DBは新設しない（[3-6](#3-6-agent-runnerプロンプト設定管理issue-149)と同様、アプリケーション設定にあたる）。
- **検証**: タイトルは空不可・改行不可・50文字以内（文字数は入力どおりに数え、保存時に前後の空白を除去する）、本文は空不可・2000文字以内、登録は50件まで（文字数はサロゲートペアを1文字と数える）。違反は400（`error`・`errors`）。ダッシュボードも同じ上限で入力中に検証し、保存ボタンを無効化する（`dashboard/src/lib/snippets.ts`）。
- **書き込みの安全性**: `orchestrator/orchestrator/snippets.py`が`threading.Lock`で読み書きを直列化し、一時ファイル＋`os.replace`で原子的に差し替える。YAMLが壊れている場合、一覧取得は空配列で応答し（オーケストレータは落ちない）、追加・更新・削除・並び替えの際は`snippets.yaml.broken-<時刻>`へ退避して空から書き直す。書き込み失敗は500。
- **内部API**（`server.py`。ダッシュボードの`/api/snippets`以下はオーケストレータへそのままプロキシする）:
  - `GET /api/snippets` — `{"snippets": [{id, title, body}, ...]}`
  - `POST /api/snippets` — `{"title", "body"}`で末尾に追加（201、追加した定型文を返す）
  - `PUT /api/snippets/{id}` — タイトル・本文を更新（並び順は変えない）。存在しない`id`は404
  - `DELETE /api/snippets/{id}` — 削除し、削除後の一覧を返す。存在しない`id`は404
  - `PUT /api/snippets/order` — `{"ids": [...]}`の順に並べ替える。`ids`が現在の全idと過不足・重複なく一致しない場合（別画面での追加・削除後の古い一覧等）は409、`ids`が文字列の配列でない場合は400。ダッシュボードは409・404を受けたら一覧を取得し直す
  - リクエストボディは64KiBまで（超過は413）。書き込み系は読み取り専用モード（`ORCHESTRATOR_READ_ONLY=1`）では403を返し、ダッシュボードはエラーを表示する。
- **返信欄での挿入**: 返信モードの「使用するモデル」セレクトの下に「定型文」セレクトを置く。返信欄を開くたびに一覧を取得し直す。選ぶと、textareaの`selectionStart`〜`selectionEnd`を本文で置き換え（範囲選択が無ければカーソル位置に挿入）、カーソルを挿入文の末尾へ移してtextareaにフォーカスを戻す（純関数`insertAtCursor`）。挿入後はセレクトを「定型文を選択…」へ戻し、同じ定型文を続けて挿入できる。`/model`ディレクティブ（`applyModelDirective`）は本文先頭の行だけを扱うため、挿入と独立して動作する。0件・取得失敗時はセレクトを無効にして管理画面へのリンクを表示し、返信の送信は妨げない。返信先未選択・送信中（`replyBusy`）は無効。
- **ダッシュボード**: サイドバー・モバイルのボトムナビの「定型文」、またはショートカット`s`で`/snippets`を開く。一覧（並び替えは上へ／下へ）と編集フォームの2ペインで、新規追加・編集・削除（確認ダイアログ付き）を行う。画面デザインは[design-prompt-dashboard-diff-snippets.md](./design-prompt-dashboard-diff-snippets.md)の依頼に基づく。

## 3. Agent Runner連携設計

### 3-1. 起動パラメータ

```bash
echo "<指示内容>" | claude -p \
  --output-format stream-json --verbose \
  --dangerously-skip-permissions \
  --chrome \
  --append-system-prompt "<ラベル自己管理指示>" \
  (--session-id <new-uuid> | --resume <session-id>)
```

- **指示内容は標準入力で渡す（issue #222）**: `claude -p "<指示内容>"`のように位置引数で渡すと、先頭が`-`/`--`（箇条書き等）の指示がオプションと解釈され`error: unknown option`で起動に失敗する。そのため`-p`のみを指定し、指示内容は`subprocess.Popen(..., stdin=subprocess.PIPE)`で起動直後に標準入力へ書き込んで閉じる（`run_agent_runner`）。`--output-format stream-json`・`--resume`・`--session-id`・`--chrome`とも併用できる。
- **実行手段の切り替え（issue #174、[要件定義書 2-5](./requirements.md#2-5-モデル選択方針)・[アーキテクチャ設計書 5章](./architecture.md#5-モデルルーティング)参照）**: 対象プロジェクトの実行手段設定が(B) LiteLLM Proxy経由の場合、`subprocess.Popen`に渡す環境変数へ`ANTHROPIC_BASE_URL`（LiteLLM Proxyのエンドポイント、例: `http://127.0.0.1:4000`）・`ANTHROPIC_AUTH_TOKEN`（LiteLLM Proxy側で発行した仮想キー）を追加する。(A) Claude Code CLI直利用の場合（LiteLLM Proxy疎通不能時のフォールバックを含む）はこれらの環境変数を設定しないだけでなく、`os.environ`（オーケストレータ自身のプロセス環境）に手動検証の残骸等でたまたま設定されていたとしても子プロセスへは明示的に除去して渡す（`run_agent_runner`）。素通しさせると、LiteLLM Proxy疎通不能時の自動フォールバック処理が実質無効化されうるため（issue #176コードレビューで指摘）。この場合はサブスクリプションOAuth認証のまま起動する（既存の起動方式のまま変更なし）。いずれの場合も子プロセスの他の環境変数（`PATH`等）は書き換えない。実行手段の解決方法（プロジェクト設定のデフォルト値・issueコメントでの都度上書き）は[4章](#4-モデルルーター設定設計)参照。
- worktreeディレクトリの指定はCLIフラグではなく、Pythonの `subprocess.Popen(..., cwd=<worktree-path>)` で行う（実際の `claude` CLIに `--cwd` フラグは存在しないため。`--add-dir` は追加の許可ディレクトリ指定であり用途が異なる）。
- `<session-id>` は `config/sessions.json`（`.gitignore`対象、コミットしない）に**issueごと**に保存する（`"{repo}#{issue_number}": "<session-id>"`、`orchestrator/orchestrator/session_store.py`）。初回ディスパッチ時はオーケストレータが `uuid.uuid4()` を生成し `--session-id` で明示的に指定してセッションを新規作成する。生成したIDを `config/sessions.json` に書き込み、同一issueへの以降の指示では `--resume <session-id>` で再開する。
  - **プロジェクト単位ではなくissue単位である理由**: 当初はプロジェクト（リポジトリ）単位で1つのセッションIDのみを`config/projects.yaml`に保存していたが、この場合同一プロジェクト内の全issueが1本のClaude Code会話を共有してしまう。あるissueが`needs-human-decision`で停止している間に別issueが同じセッションで進行・完了すると、後から前者issueを`--resume`で再開した際、セッションの直近の会話文脈（別issueの完了報告）を引きずってしまい、再開したissue本来の内容に取り組まれない不具合が発生した（issue #32）。issueごとに独立したセッションを持つことで、他issueの進行状況に文脈が左右されないようにする。
- `--output-format stream-json --verbose` により、実行結果をツール呼び出し・メッセージ単位のNDJSON（1行1JSON）として逐次標準出力に取得する。`--verbose` は `-p`（非対話モード）で `stream-json` を使う場合にCLIが必須とするフラグ。ストリームの最後に出力される `"type":"result"` のイベント（`result` フィールド等を含む）を3-2のissueコメント要約に利用する。当初は `--output-format json`（完了後に最終結果のみを一括出力）を使っていたが、この形式ではプロセス終了まで標準出力に一切何も書き出されず、実行時間の長いタスク（数十分〜）では「ログファイルが更新されない状態」が続き、実行中の進捗を外部から確認する手段が無かったため変更した（issue #49）。
- `--append-system-prompt` により、[1章](#1-データモデル状態遷移設計)でAgent Runner自身の責務とした`needs-human-decision`・`status:in-review`へのラベル自己付与（対象issue番号・リポジトリ名・具体的な`gh issue edit`コマンドを含む）を、指示内容の文面によらず毎回明示する（`agent_runner.py`の`AGENT_RUNNER_LABEL_INSTRUCTION`）。当初この指示が無く、PR作成後もラベルが`status:in-progress`のまま遷移しない事例が発生したため導入した（issue #33）。
  - **CI完了待ちを誤って判断待ちにしないための追記**: PR作成後のCI完了待機中に、Agent Runnerが「CI完了を監視中」とissueコメントに書きつつ`needs-human-decision`へ遷移させてしまう事例が発生した（issue #152）。当初は`AGENT_RUNNER_LABEL_INSTRUCTION`に、CIが`PENDING`/`IN_PROGRESS`の間は`needs-human-decision`を使わず`gh pr view --json statusCheckRollup`をBashツールで`sleep`を挟みながら繰り返し確認するポーリングによりセッション内で待機を継続する旨を明記していたが、この指示手段自体がBashツールの長時間`sleep`チェーン検知でブロックされ実行不能であり、代替のMonitorツールにも20分のハードタイムアウトがあるため、CIがそれより長くかかると強制終了させられ、`run_agent_runner`側の正常終了時決定的フォールバック（後述）が意図しない`needs-human-decision`遷移を引き起こす形で同症状が再発した（issue #86実行ログでの実地確認、issue #173）。そのため「sleepポーリングで待つ」指示は撤回し、**CI完了検知・後続処理の自動再開はオーケストレータのポーリング（3-5節`orchestrator.ci_watcher`）に委ね、Agent Runner自身はCI待機のため意図的にターンを終了する際に機械可読マーカー（`agent_runner.CI_WAIT_MARKER_PREFIX`、対象PR番号を含む）を最終応答に埋め込むだけでよい**方式に変更した。同じ理由から`.claude/skills/fix-github-issue/SKILL.md`のCI完了待機ステップにも同内容を明記している。
- 同様に`--append-system-prompt`で、動作確認用にorchestrator・dashboardを別インスタンスとして起動・停止する場合は`bin/dev_instance.sh start|stop`を使い、`pkill` / `killall` / ポートからPIDを探してのkillなど名前・ポート指定で止める操作をしないよう毎回明示する（`agent_runner.py`の`AGENT_RUNNER_DEV_INSTANCE_INSTRUCTION`、issue #238）。運用インスタンス・他worktreeのインスタンスは`ps`上で見分けがつかず、そうした停止操作が運用中のプロセスを巻き込むため。`bin/dev_instance.sh`は起動したプロセスグループをworktree内の`.dev-run/`へ記録し、`stop`は記録とPGID・目印環境変数が一致するものだけをkillする。同内容はproducer-deskの`CLAUDE.md`にも記載している。さらにissue #241で、確認用ダッシュボードは`NODE_ENV`を外して起動する（`NODE_ENV=production`のままだと`next dev`が500になる）こと、確認用インスタンスは読み取り専用モード（`ORCHESTRATOR_READ_ONLY=1`）で`nosetech/producer-desk`を対象に起動するため実issueへの書き込みが起きないこと、画面の見た目を確認できなかった場合はその原因をPRコメント・最終応答に明記することを指示文へ追加した。issue #244で、dashboardもorchestratorと同じ環境変数`PROJECTS_CONFIG_PATH`等で設定ファイルを読むようにし、確認用ダッシュボードのために`config/projects.yaml`等を直接置いたり書き換えたりせず`bin/dev_instance.sh`の環境変数経由で渡すよう指示文へ追加した。読み取り専用モードでは、ディスパッチ・ラベル変更・issueコメント投稿・Slack通知（`close_watcher` / `comment_watcher` / `ci_watcher`による自動書き込みを含む）を行わず、書き込み系の内部API（指示・再実行・issue作成・設定変更・プロンプト編集）は403を返し、参照系APIと再取得（`POST /api/refresh`系）のみ動作する。
- 同様に`--append-system-prompt`で、Agent Runnerが調査結果の報告等の目的で`gh issue comment`等を用いてissueに直接コメントを投稿する場合は、本文末尾に`github_client.BOT_COMMENT_MARKER`（`<!-- producer-desk:bot-comment -->`）を必ず付与するよう毎回明示する（`agent_runner.py`の`AGENT_RUNNER_COMMENT_MARKER_INSTRUCTION`）。オーケストレータ内部の通知処理（`github_client.post_comment`）はこのマーカーを自動付与するが、Agent Runner自身が`gh`コマンドを生で叩く経路はこの仕組みを経由しないため付与漏れが起こり得る。マーカーが無いと[2-3「共通仕様」](#共通仕様)のコメント監視処理（`comment_watcher.py`）が自分自身の投稿を人間からの新規指示と誤検知し、同一内容を無限に再ディスパッチしてしまう（ラベルも`needs-human-decision`→`status:in-progress`に巻き戻る。issue #43）。
- 同じ指示（`AGENT_RUNNER_COMMENT_MARKER_INSTRUCTION`）内で、セッション終了時の最終応答は3-2の通り`run_agent_runner`が自動的に「Agent Runner実行結果:」というissueコメントとして無条件に投稿する旨も明示し、対応完了時にAgent Runner自身が重ねて完了報告コメントを投稿する必要はないことを伝える。能動的なissueコメント投稿は、長時間かかる作業の途中経過報告など、最終応答を待たずに人間へ可視化する価値がある場合に限定する。当初この案内が無かったため、AI自身の能動的な完了報告コメントと、オーケストレータによる無条件の自動投稿とがほぼ同時刻・同内容で重複して投稿される事例が複数のissueで発生した（issue #84）。
- `Artifact`ツールが使えない場合（未ログイン・ツール無効等）はフォールバックしない。ブラウザ操作ツールでの代替取得は不正確になりうるため`Artifact`の代替にはせず、その旨を実行結果コメントに明記してその場で作業を停止し、`needs-human-decision`として人間の確認を仰ぐ。`Artifact`で値を取得できた場合、実装後はブラウザ操作ツール（`mcp__claude-in-chrome__*`）で完成品とデザインのプレビューを並べて最終的な見た目の一致を確認する（これは数値の取得手段ではなく完成後のセルフレビュー用途）。
- `--chrome` フラグにより、Claude in Chrome連携を明示的に有効化する。`claude -p`（非対話モード）はこの連携がデフォルト無効で、フラグなしでは`mcp__claude-in-chrome__*`ツール自体が存在せず、上記の実装後確認が機能しない（issue #33の追加原因調査で判明）。
  - **運用上の前提**: デザインは Claude の Artifacts にあり、`Artifact`ツール（`list`/`read`）で取得する（旧Claude Designの`DesignSync`は使わない）。利用にはClaude Codeが`claude.ai`アカウントで`/login`済みであることが必要で、同一ホスト・同一OSユーザーで動く以降の`claude` CLI呼び出し（Agent Runnerの`claude -p`を含む）からその認証が使える。`claude -p`では`Artifact`ツールが既定で無効のため、下記のとおり環境変数`CLAUDE_CODE_ARTIFACT=1`で有効化する。Agent Runner自身が実行時に認証フロー（ブラウザでのOAuth同意等、人間の操作が必要な手順）を行うことはできないし、行う必要もない。運用開始前にホスト上で一度だけ人間が`claude.ai`にログインしておけば足りる（Chrome連携時の「事前にログイン状態を維持しておく」運用と同じパターン）。実行時に`Artifact`が使えない場合、Agent Runnerはその旨を実行結果コメントに明記し、`needs-human-decision`として人間の確認を仰ぐ。
- **`Artifact`ツールの有効化（issue #292）**: `claude -p`は`Artifact`ツールが既定で無効（ツール一覧・`ToolSearch`にも出ない）のため、`--chrome`と同様に子プロセスの環境変数`CLAUDE_CODE_ARTIFACT=1`で明示的に有効化する（`OLLAMA_BENCH_PATH`と同じ階層で`run_agent_runner`が設定。`env_overrides`で上書き可能な順序は変えない）。全プロジェクト・(A)/(B)両方に適用し、プロジェクトごとの設定は設けない。使うかどうかは各プロジェクトのCLAUDE.mdの指示に委ねる。検証はClaude Code v2.1.322で、`--tools default,Artifact`や`CLAUDE_CODE_ARTIFACT_TOOLSET=1`では有効にならなかった。**この環境変数は`claude`本体から見つけた非公式のもので、CLIのバージョンアップで挙動が変わりうる。** 親プロセスの`CLAUDE_CODE_DISABLE_ARTIFACT`は子プロセスへ引き継がない。`publish`/`delete`もヘッドレスで使えうるが、`--dangerously-skip-permissions`で動く他のツールと同水準として許容する。
- **ユーザー個別のClaude Code設定は適用されない**: Agent Runnerは`claude -p`によるheadless（非対話）実行であるため、対話セッションでは有効なユーザー個別の`~/.claude/settings.json`のカスタマイズ（`mcp_tool`タイプの`SessionStart`フック等）やグローバル`CLAUDE.md`の指示は、Agent Runner実行時には適用されない場合がある。実際に、利用者の`~/.claude/settings.json`に設定されたInkdropノート読み込み用`SessionStart`フック（`mcp_tool`タイプ）が「mcp_tool hooks are not available for the 'SessionStart' hook event (no MCP client context)」というエラーで機能せず、フック経由で読み込むはずだった回答言語ルールが一切適用されなかった事例が確認されている（issue #139）。この制約により、Agent Runnerへ指示を確実に伝える手段は、本節の`--append-system-prompt`か、対象プロジェクト自身の`CLAUDE.md`（worktreeのcwd配下にあり確実に読み込まれる）に明記する方法のみである。
- **MCPサーバーが必要とする環境変数はシェル設定から継承されない**: `~/.claude.json`の`env`に書かず`~/.zshrc`等の`export`に頼っているMCPサーバーは、launchd起動のオーケストレータがシェル設定を読まないため`claude -p`に環境変数が届かず、接続エラーになる（issue #364のAgent Runner実行結果で確認）。Agent Runnerの子プロセスはオーケストレータの環境変数を継承するため、MCPサーバーの利用に環境変数が必要な場合は、`.env`（配布版はルート直下、開発版は`orchestrator/.env`）に記載する。`dist/.env.example`・`orchestrator/.env.example`に記載例がある。

### 3-2. 監視方法

- **ヘルスチェック**: ワンショット実行のため常時稼働のプロセス監視（ヘルスチェックエンドポイント等）は設けない。プロセスの終了コード（0=正常終了、非0=異常終了）を確認する。異常終了時はissueにコメントを投稿し、`needs-human-decision` ラベルに遷移させて人間の確認を促す（正常終了時のラベル遷移は、Agent Runner自身が実行中に `gh` コマンドで行う自己付与を第一とする。[1章](#1-データモデル状態遷移設計)参照）。**実行中の進捗確認は、プロセス監視ではなく後述のログ収集（`tail -f`によるリアルタイム追跡）で行う（issue #49）。**
  - **異常終了時のコメント文面**: 異常終了は大抵の場合APIリミット到達（429）が原因であり、その場合は終了コード・ログパスを提示しても人間が読むべき情報にならない（issue #146）。`run_agent_runner`はNDJSON出力の最後の`"type":"result"`イベント（`_parse_result_payload`、利用量記録用の`_extract_usage_records`と共通の抽出処理`_classify_run_error`（issue #60）を経由）から`is_error`/`api_error_status`を参照し、`api_error_status == 429`かつ`usage_store.parse_limit_reset_text()`で`result`の自由文から解除予定時刻（例: `resets 1pm (Asia/Tokyo)`）を抜き出せた場合に限り、「Claude CodeのAPI利用リミットに達したため停止しました」という趣旨のメッセージ（解除予定時刻付き）に切り替える（`agent_runner.py`の`_build_failure_comment`）。**429到達時でも`result`が空・非文字列で解除予定時刻等の情報が一切得られない場合は、情報量ゼロのメッセージにするより従来通り終了コード・ログパスを含むメッセージにフォールバックする**（予期しない例外等も同様）。**429以外の異常終了では、`result`が非空の文字列として得られていればコメント本文に「エラー内容: <result>」として含め（2000文字を超える場合は切り詰めて「…（省略、詳細はログを参照）」を付す）、ログパスも詳細調査用に併記する。`payload`が`None`（NDJSON出力が壊れている・`result`イベントが無い）または`result`が空/非文字列の場合は従来通りログパスのみのメッセージにフォールバックする（issue #190）**。いずれの場合も`needs-human-decision`へのラベル遷移自体は変わらない。
    - **利用リミット待ちマーカー（issue #331）**: 429到達時に、解除予定時刻の記述を`usage_store.parse_limit_reset_at()`で絶対時刻に変換できた場合は、コメント本文に「解除予定の<M/D HH:MM>（JST）を過ぎたら同じセッションで自動的に再開する。別モデルで今すぐ再開・自動再開の取り消しはダッシュボードの判断待ちカードから行う」旨を加え、機械可読マーカー`<!-- producer-desk:limit-wait {"reset_at": "<ISO 8601>", "attempt": <連続回数>} -->`（`limit_wait.LIMIT_WAIT_MARKER_PREFIX`）を埋め込む。変換できない場合・プロジェクト設定`limit_auto_resume: false`・(B) LiteLLM Proxy経由での実行時はマーカーを付けず従来どおりの文面にする。連続の自動再開が上限（`limit_auto_resume_max_attempts`、既定3回）に達した場合もマーカーを付けず、その旨を本文に書く。遷移先はいずれも`needs-human-decision`（[3-5-1](#3-5-1-利用リミット解除時の自動再開issue-331)参照）。
- **正常終了時の決定的フォールバック**: プロセスが正常終了（exit 0）しても、Agent Runnerが上記の自己申告ラベル遷移（`AGENT_RUNNER_LABEL_INSTRUCTION`）を実行し忘れることがある（issue #70）。正常終了時、issueは必ず「PR作成済み（`status:in-review`）」「人間への確認が必要（`needs-human-decision`）」のいずれかに到達している設計であるため、オーケストレータは`run_agent_runner`の成功分岐でissueコメント投稿後に現在のラベルを再取得し、`status:in-progress`のまま変化していなければ（＝`needs-human-decision`・`status:in-review`いずれにも自己遷移していなければ）常に異常とみなし、`needs-human-decision`へ強制的に遷移させる（`result`テキストの自然文判定は行わない。既存の「異常終了時は`needs-human-decision`に強制遷移」ロジックと対称的な構造。issue #78）。Agent Runnerが既に自己遷移済みの場合、`transition_label`の冪等性によりこのフォールバックは何も行わない。
  - **遷移先の判定（issue #274）**: `status:in-progress`のまま正常終了した場合、作業ブランチ（worktreeのカレントブランチ）をheadとするオープンPRがあれば、既存PRへの追加pushだけで終えて自己遷移を怠ったケースとみなして`status:in-review`へ遷移させる（あわせてPR本文へのissue参照補完を行う）。オープンPRが無い（または判定に失敗した）場合のみ従来どおり`needs-human-decision`へ遷移させる。CI待ちマーカーがある場合は従来どおりスキップする。また`AGENT_RUNNER_LABEL_INSTRUCTION`に「既存PRへの追加pushで終える場合も最終的に`status:in-review`へ遷移させる」旨を明記している。
  - **CI完了待ちとの区別（issue #173）**: 上記フォールバックは当初「`status:in-progress`のまま正常終了＝常にラベル遷移漏れ」と一律に扱っており、CI完了待ちのため意図的に（`AGENT_RUNNER_LABEL_INSTRUCTION`の指示通りに）ターンを終了したケースも区別できずに`needs-human-decision`へ落としてしまっていた。`run_agent_runner`は現在、最終応答（`result`）から`agent_runner.extract_ci_wait_marker`でCI待機マーカーの有無を確認し、マーカーが検出された場合のみこのフォールバックをスキップして`status:in-progress`を維持する。CI完了の検知・後続処理の自動再開は3-5節の`orchestrator.ci_watcher`が担う。
- **ログ収集**: ログファイル（`logs/<repo>/<timestamp>.log`、`<timestamp>`はJST基準の`%Y%m%dT%H%M%S`。UTC基準・末尾`Z`表記だった旧形式から、`usage_store.py`の`_JST`と同じ前例に合わせて変更した。issue #114）はディスパッチ開始時点で作成し、以降は `claude` CLIの標準出力（NDJSON、3-1参照）を1行読むたびに都度ファイルへappendする（`agent_runner.py`の`_stream_process_output`。`subprocess.Popen`でプロセスを起動し、完了を待たずに読み取りを進める）。標準エラー出力は `stderr=subprocess.STDOUT` で標準出力ストリームに合流させ、取りこぼしを防ぐ（別スレッドでの並行読み取りは実装が複雑になる割に効果が変わらないため採用しなかった）。この方式により、実行中に `tail -f logs/<repo>/<timestamp>.log` でリアルタイムに進捗を追える（issue #49。旧方式では `subprocess.run(capture_output=True)` でプロセス終了まで標準出力・標準エラーをメモリにバッファし、終了後に一度だけログファイルへ書き出していたため、実行時間の長いタスクでは終了までログファイルが一切更新されなかった）。加えて、プロセス終了後にNDJSON全体から最後の `"type":"result"` イベントを取り出し（`_parse_result_payload`）、その `result` フィールドを要約としてissueコメントに投稿し、ダッシュボードのプロジェクト状況表示と連動させる。
- **個別実行ログの保持クリーンアップ**: 「1実行＝1ファイル、実行完了まで同一ファイルへ追記」という書き込み方式自体は変更しない（NDJSONの一貫性・`tail -f`の継続性を壊さないため）。`run_agent_runner`の実行完了直後（正常終了・異常終了・worktree不在による早期リターンいずれの場合も）に、`agent_runner.py`の`cleanup_old_agent_logs`が当該リポジトリの`logs/<repo>/`配下を走査し、**更新日時（mtime）**が`log_retention_days`（2-1の`config/projects.yaml`設定値、既定7日）より古い`*.log`ファイルのみを削除する。ファイル名に埋め込まれた実行開始時刻ではなくmtimeで判定するのは、`_stream_process_output`が1行書くたびに`flush()`するため実行中のファイルは常にmtimeが「今」に近く、実行中は経過日数のカウントが始まらないため（`DispatchQueue.is_active()`等の別途のフラグ管理は不要。issue #114）。

### 3-3. オーケストレータ⇔Agent Runnerのインターフェース仕様

- オーケストレータはPythonの `subprocess`（`Popen`）でClaude Code CLIを直接起動し、標準出力を逐次読み取りながら、プロセス終了時に終了コードを取得する（HTTP等の別プロセス間APIは設けない）。ディスパッチ元の`dispatch_fn`から見た`run_agent_runner`の呼び出し自体は同期的（プロセスの完了を待って戻る）であり、この点は`--output-format json`を使っていた旧方式から変わらない（issue #49で変更したのはCLIの出力形式とログ書き出しタイミングのみで、呼び出し側インターフェースは維持）。
- 1プロジェクトにつき同時に1つの `claude -p` プロセスのみ実行する（同一worktreeへの同時書き込みを避けるため、ディスパッチ中は当該プロジェクトの新規ディスパッチをキューイングする。キューの詳細は[2-3「プロジェクト単位のディスパッチキュー」](#プロジェクト単位のディスパッチキュー)参照）。

### 3-4. オーケストレータ自身のログ出力設計

`server.py`・`aggregation.py`・`instruct.py`・`worktree.py`・`agent_runner.py`は`logging.getLogger(__name__)`でロガーを取得するのみで、ハンドラ・フォーマッタ・レベルの設定（`logging.basicConfig()`相当）は`main.py`の`main()`冒頭で一度だけ呼ぶ`orchestrator/orchestrator/logging_config.py`の`configure_logging()`に集約する（issue #114。以前はこの設定が無く、Pythonのデフォルト（レベル`WARNING`以上）で出力されていたため、`logger.info()`/`logger.debug()`が実質握りつぶされていた）。

- **フォーマット**: `logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")`。`%(asctime)s`はOSのタイムゾーン設定に依存しないよう、`formatTime`をオーバーライドしてJST（`Asia/Tokyo`）基準に固定する（`usage_store.py`の`_JST`と同じJST定義を`orchestrator/timezone.py`に切り出し共有する）。
- **レベル制御**: 環境変数`ORCHESTRATOR_ENV`で切り替える。未設定時は`production`扱いで`INFO`以上のみ、`development`指定時は`DEBUG`以上（全レベル）を出力する。`bin/start.sh`はこの変数を明示的に設定せず起動するため、運用時は常に`production`相当となる。
- **ローテーション**: `JstMidnightRotatingFileHandler`（`logging.handlers.TimedRotatingFileHandler(when="midnight", backupCount=log_retention_days)`のサブクラス）で`logs/orchestrator.log`に直接書き込む（`log_retention_days`は2-1の`config/projects.yaml`設定値、既定7日。自前でのファイル走査・削除は実装せず標準機能に委譲する）。標準ハンドラの0時判定はOSのローカル時刻に依存し、ログ内の時刻（JST固定）と区切りがずれうるため、サブクラスで0時判定と世代ファイル名（`*.log.YYYY-MM-DD`）の日付をJSTに固定している（issue #254）。二重書き込みを避けるため、コンソール向けの`StreamHandler`は追加しない。
- **ロガーを経由しない出力の日次ローテーション（issue #254）**: `configure_logging()`呼び出し前のクラッシュ・未捕捉例外のトレースバックなどloggingを経由しない出力（`logs/orchestrator.stderr.log`）と、Next.jsのstdout/stderr（`logs/dashboard.log`）は、`bin/start.sh`が本体の出力を`orchestrator/orchestrator/log_rotator.py`（`python -m orchestrator.log_rotator --path <file>`）へパイプして書き出す。ローテータは標準入力を1行ずつ読み、同じ`JstMidnightRotatingFileHandler`でそのまま（タイムスタンプ等を付与せず）書き出すため、`orchestrator.log`と同じ日次ローテーション・`log_retention_days`世代保持・JST基準になる。シェルの`>>`リダイレクトだと、`TimedRotatingFileHandler`のrename後もシェルのfdが旧inodeへ書き込み続け、肥大化が再発する（issue #114）ため、書き込み側のプロセス自身がファイルを開き直す方式にしている。PIDファイルには引き続き本体（python / next）のPIDを記録し（プロセス置換の`$!`）、本体が終了するとパイプがEOFになりローテータも自然に終了するため、`bin/stop.sh`の変更は不要。ローテータは書き出しエラーや保持日数の設定読み込み失敗でも終了せず継続する（落ちると本体がSIGPIPEを受けるため）。`orchestrator`は`PYTHONUNBUFFERED=1`で起動し、パイプ経由でも出力が遅延しないようにしている。`bin/dev_instance.sh`の確認用インスタンスは短命で`.dev-run/`配下に出力するだけのため、ローテーション対象外のままとする。
- **`main.py`の`print()`置き換え**: 起動時メッセージ（読み込んだプロジェクト一覧・APIサーバーのURL等）はすべて`logger`経由に置き換え、上記4ファイル・`agent_runner.py`と同一の出力系統・フォーマットに統一する。

### 3-5. CI完了待機中の自動再開（issue #173）

issue #152/#153は「Agent Runnerが能動的にCI待ちを`needs-human-decision`と誤判断する」経路のみを塞いだ修正だったが、issue #86の実行ログから、以下3点の構造的要因により同症状（CI待ち中に判断待ちへ落ちる）が別経路で再発することが判明した。

1. 当初指示していた「Bashツールで`sleep`を挟んだポーリング」は、Bashツールの長時間`sleep`チェーン検知でブロックされ、そもそも実行できない。
2. ブロック時に案内される代替手段のMonitorツールにも20分のハードタイムアウトがあり、CIがそれより長くかかると実際の完了を待たずに強制終了させられる。
3. Monitorの強制終了を受けてAgent Runnerが（能動的に`needs-human-decision`を選ぶのではなく）ただターンを終了すると、3-2節の「正常終了時の決定的フォールバック」（issue #78由来、`status:in-progress`のまま正常終了＝ラベル遷移漏れとみなす設計）が、CI待ちでの意図的な終了もラベル遷移漏れと区別できず無条件に`needs-human-decision`へ遷移させてしまう。

このため、CI待ちの待機手段自体をAgent Runnerのセッション内ポーリングからオーケストレータ側のポーリングへ切り出した。

- **Agent Runner側**: CIが`PENDING`/`IN_PROGRESS`の間、`sleep`ポーリングは行わず、`status:in-progress`のままターンを終了してよい。その際、最終応答に機械可読マーカー（`agent_runner.CI_WAIT_MARKER_PREFIX` = `<!-- producer-desk:ci-wait`、本文は`{"pr_number": <PR番号>}`）を埋め込むよう`AGENT_RUNNER_LABEL_INSTRUCTION`で指示する（3-1節）。この最終応答は`run_agent_runner`によって`BOT_COMMENT_MARKER`付きでissueコメントとしてそのまま投稿されるため、マーカーはissueコメント上にも残る。
- **`run_agent_runner`側**: 正常終了時、最終応答から`agent_runner.extract_ci_wait_marker`でこのマーカーを検出した場合に限り、3-2節の決定的フォールバックをスキップして`status:in-progress`を維持する（マーカーが無ければ従来通り`needs-human-decision`へ強制遷移する。issue #78の安全網自体は維持）。
- **オーケストレータ側（`orchestrator/orchestrator/ci_watcher.py`）**: 5分間隔のポーリングサイクル（`main.py`の`on_issues_fetched`、`close_watcher`・`comment_watcher`と並ぶ処理）のたびに、`status:in-progress`のissueの最新コメントを確認し、CI待機マーカーが付いていれば`process_ci_waiting_issues`が対象PRのCIステータス（`github_client.get_pr_status_check_rollup`、`gh pr view --json statusCheckRollup`）を確認する。
  - CIが完了していれば、`DispatchQueue.enqueue`でAgent Runnerをresumeし（既存セッションがあるため自動的に`--resume`となる）、後続処理（レビュー結果の確認・PRコメント投稿・ラベル遷移判断）の継続を促すメッセージを渡す。
  - CIが未完了なら次回ポーリングまで待つ。
  - 既にディスパッチ中（前回ポーリングでのresumeが進行中等）のissueは`DispatchQueue.is_active`で判定しスキップし、二重ディスパッチを避ける。
- **無限待機の防止**: `CiWaitTracker`がissueごとにCI待機マーカーを最初に検出した時刻を記録し、`CI_WAIT_TIMEOUT`（既定6時間、`config/projects.yaml`の`ci_wait_timeout_hours`で変更可）を超えてもCIが完了しない場合は、オーケストレータが直接`needs-human-decision`へ遷移させ、その旨をissueコメントで通知するフェイルセーフを備える。

### 3-5-1. 利用リミット解除時の自動再開（issue #331）

[要件定義書 3-4](./requirements.md#3-4-コスト制約)の「(A)選択時は利用リミット到達時にリセットまで待機する」を、3-5節のCI待ちと同じ「マーカー＋オーケストレータのポーリング」方式で実現する。

- **解除予定時刻の絶対時刻化**: `usage_store.parse_limit_reset_at(text, recorded_at)`が、`parse_limit_reset_text`で抜き出した記述（実ログで確認済みの`resets 1pm (Asia/Tokyo)` / `resets 6:30pm (Asia/Tokyo)`のほか、日付付きの`resets Nov 28, 3pm (...)`・`resets Nov 28 at 3pm`、24時間表記の`resets 13:00`）を、記録時刻を基準にタイムゾーン付きの絶対時刻へ変換する。時刻のみなら記録時刻以降で最初にその時刻になる日時、日付付きなら記録時刻の年（1日以上過去になる場合は翌年）とする。括弧内のタイムゾーン名は`zoneinfo`で解決し、無いときはJSTとみなす。書式不明・解決できないタイムゾーン名・am/pmも分も無い時刻（12/24時間表記が判別できない）は`None`を返し、推測で補わない。
- **Agent Runner異常終了時**: 3-2節のとおり、変換できた場合に限り失敗コメントへ利用リミット待ちマーカーを付け、`needs-human-decision`へ遷移させる（判断待ち一覧に出して人間が選べるようにするため、`status:in-progress`には残さない）。プロジェクト設定（`config/projects.yaml`の`Project`）の`limit_auto_resume`（既定`true`）が`false`なら付けない。
- **オーケストレータ側（`orchestrator/orchestrator/limit_watcher.py`）**: `main.py`の`on_issues_fetched`から、`ci_watcher`の後にポーリングのたびに`process_limit_waiting_issues`を呼ぶ。対象は、OPENかつ`needs-human-decision`で、**最新コメント**が利用リミット待ちマーカー付きのBot投稿（`BOT_COMMENT_MARKER`付き）のissue。
  - 現在時刻が解除予定時刻＋余裕（`LIMIT_RESUME_GRACE`、3分）以降になったら、`status:in-progress`へ冪等に遷移させ（`transition_label`）、`DispatchQueue.enqueue`で既存セッションを`--resume`する。再開メッセージは「解除予定時刻を過ぎたため自動で再開した。中断した作業の続きを進める」趣旨で、連続回数のマーカー`<!-- producer-desk:limit-resume {"attempt": n} -->`を含む。
  - 既にディスパッチ中（`DispatchQueue.is_active`）のissueはスキップする。`gh`の失敗はポーリングループへ伝えず警告ログを出し、次回に再試行する。読み取り専用モード（`ORCHESTRATOR_READ_ONLY=1`）では`on_issues_fetched`自体が何もしないため自動再開しない。
  - マーカーの後に人間のコメント（返信・`/model`指定）や取り消しコメントが付けば、最新コメントではなくなるので自然に対象外になる。待機状態はコメントから毎回導けるため、オーケストレータを再起動しても待機は失われない（追加の永続化ファイルは持たない）。
- **無限ループ防止**: 自動再開後にまた429になった場合、`run_agent_runner`は再開メッセージの連続回数を引き継いで`attempt + 1`のマーカーを付ける。上限（`limit_auto_resume_max_attempts`、既定3）を超える場合はマーカーを付けずに判断待ちで止め、その旨をコメントする。人間の指示で再開した場合は回数が0から数え直しになる。
- **人間の選択肢（ダッシュボードの判断待ちカード）**: 集計API（`GET /api/state`）は判断待ちissueに`limit_wait: {"reset_at", "attempt"}`（自動再開予定のときのみ、それ以外は`null`）を付けて返す。カードは「利用リミット待ち」と自動再開予定時刻・残り時間を表示し、次の操作を提供する。
  - **別モデルで今すぐ再開**: LiteLLMのモデルエイリアス（プロジェクト設定API`GET /api/projects/{repo}/settings`の`available_models`）を選び、既存の`instruct`で`/model litellm:<alias>`行＋再開メッセージをissueコメントとして投稿する（[4章](#実行手段の選択自走タスク本体issue-174)の都度指示）。この指定は`execution_overrides.json`に保存され以降も使われるため、UIでその旨と`/model claude_code`で戻せることを示す。
  - **自動再開を取り消す**: `POST /api/projects/{repo}/issues/{issue_number}/limit-wait/cancel`（[2-3](#2-3-指示出しapi内部api)）で取り消しコメントを投稿する。判断待ちのまま、返信での指示を待つ。
- **対象外**: AI計画ジョブ（`issue_plan.py`の`limit`失敗）の自動再試行、(B) LiteLLM Proxy経由のプロバイダ側レート制限（429）。

### 3-6. Agent Runnerプロンプト設定管理（issue #149）

Agent Runner起動時に`--append-system-prompt`で渡す指示文（`agent_runner.py`の7定数）。これらとは別に、計画生成用の`plan_issue_instruction`（`issue_plan.py`）も同じ仕組みで編集できると、承認時の定型コメント（`instruct.APPROVE_DEFAULT_MESSAGE`）は、ダッシュボードから閲覧・編集できる。

- **保存形式**: `config/prompts.yaml`（`.gitignore`対象、`config/projects.yaml`と同様にオーケストレータのみが読む設定ファイル）。キー→本文の**上書き分のみ**を`prompts:`配下に保持し、キーが無ければコード内蔵のデフォルト値を使う。デフォルトと同一の本文を保存した場合・リセットした場合は上書きを削除する。パスは環境変数`ORCHESTRATOR_PROMPTS_PATH`で上書きできる。独自DBは新設しない（issueの状態管理を正とする方針はissue状態に関するもので、本設定はアプリケーション設定にあたる）。
- **編集対象**: AIの動作に影響する以下10種をすべて編集可能とする（使ってみて不要なものは対象から外していく）。

  | キー | 内容 | 必須トークン |
  | --- | --- | --- |
  | `label_instruction` | 状態ラベル遷移・CI待ちマーカーの指示 | `needs-human-decision` / `status:in-review` / `"pr_number"` / `<!-- producer-desk:ci-wait` |
  | `comment_marker_instruction` | コメントマーカー付与・最終応答の扱い | `<!-- producer-desk:bot-comment -->` |
  | `pr_instruction` | PR作成時の指示（現状はPR本文の`Closes #<issue番号>`記法） | なし |
  | `final_message_instruction` | 最終応答（人間向けissueコメント）の書き方 | なし |
  | `language_instruction` | 最終応答（「Agent Runner実行結果:」コメント）・issueコメント・PR本文を日本語で書かせる指示。グローバルCLAUDE.mdが適用されず、対象プロジェクトのCLAUDE.mdに言語指定が無いと途中から英語になる事象（focara#203）への対策 | なし |
  | `attachment_instruction` | UI変更のレビュー用の画像・動画添付（`gh issue comment --attach`、静止画優先、`.webm`録画）の指示 | なし |
  | `dev_instance_instruction` | 動作確認用のorchestrator・dashboardを`bin/dev_instance.sh`経由で起動・停止させ、名前・ポート指定のkill（`pkill`等）の禁止、`NODE_ENV`の除去、読み取り専用モード、見た目を確認できなかった場合の原因明記の指示（issue #238・#241） | なし |
  | `plan_issue_instruction` | 新規タスク作成の「AIに計画してもらう」で、やりたいことからissueのタイトル・本文を作成させる指示（出力JSON形式、読み取り専用の制約。issue #287） | `"title"` / `"body"` |
  | `approve_default_message` | 判断待ち承認時の定型コメント | なし |
  | `user_name` | ユーザーの呼称（既定「ユーザー」） | なし |

  `user_name`は指示文ではなく、各指示文中でユーザーを指す語を差し替えるための設定で、他の指示文から`{user_name}`として参照される。必須トークンの理由文・項目説明に含まれる`{user_name}`も、APIが設定済みの呼称で展開して返すため、ダッシュボードの表示にも反映される。改行・波括弧を含まない短い語句のみ許可する。変更前に保存済みの指示文が「人間」等と直書きしている場合はそのまま残る（デフォルトに戻すか手動で`{user_name}`へ書き換える）。

- **検証（保存時）**: 以下に違反する本文は保存を拒否する（HTTP 400、`errors`に理由を列挙）。
  - プレースホルダは`{repo}`・`{issue_number}`・`{user_name}`のみ許可する（展開されない`approve_default_message`・`user_name`自身は不可）。それ以外の`{xxx}`は拒否する。JSON例示の`{"used": true}`のような波括弧は識別子形式でないためそのまま使える。展開は`str.format`ではなく単純な文字列置換で行うため、`{{ }}`のエスケープは不要。
  - 上表の必須トークン（オーケストレータが依存する状態ラベル名・機械可読マーカー等）が欠けている本文は拒否する。削除すると、判断待ち・レビュー待ち一覧への表示、CI待ち後の自動再開、無限再ディスパッチ防止、ローカルLLM利用量の記録がそれぞれ壊れるため。ダッシュボードはこの必須トークンと理由を編集画面に常時表示する。
  - 空文字は拒否する。
- **必須トークン検証の限界**: 文字列の**部分一致のみ**を確認する。トークンの前後の書式（マーカーの閉じ`-->`、JSON本文の形等）が正しいか、トークンが指示として意味のある位置にあるかは確認しない。このためダッシュボードの必須トークン説明パネルにも、その旨の注意文を表示する。マーカー本文のJSONキー（`"pr_number"`・`"used"`）は、オーケストレータがパースに使うため必須トークンに含めている。
- **フォールバック**: `config/prompts.yaml`が手編集等で検証に通らない上書きを含む・YAMLとして壊れている場合も、Agent Runnerの起動自体は止めず、警告ログを出してデフォルト値を使う。
- **書き込みの安全性**: `config/prompts.yaml`は`prompts`キーのみを持つ。書き込みは同一ディレクトリの一時ファイルへ書いてから`os.replace`で差し替える（Agent Runner起動・一覧取得が書き込み途中の内容を読まないようにするため）。保存・リセット時にYAMLが壊れていれば、`prompts.yaml.broken-<時刻>`へ退避したうえで上書きし、UIから復旧できるようにする。書き込み自体に失敗した場合はHTTP 500を返す。
- **反映タイミング**: `build_system_prompt`が`build_claude_command`の呼び出し（＝Agent Runner起動）のたびに設定を読み直すため、再起動不要で**次回起動分から**反映される。実行中のセッションには反映されない（ダッシュボードの編集画面上部に常時注記する）。
- **内部API**（`server.py`）:
  - `GET /api/prompts` — 全プロンプトの一覧（`key`/`title`/`description`/`text`/`default`/`is_default`/`required_tokens`/`placeholders`）
  - `PUT /api/prompts/{key}` — `{"text": "..."}`で本文を保存。ボディがJSONオブジェクトでない・`text`が文字列でない・検証エラーは400（`error`・`errors`）、未知のキーは404、256KiB超は413、書き込み失敗は500
  - `DELETE /api/prompts/{key}` — 上書きを削除しデフォルトへ戻す
- **ダッシュボード**: サイドバーの「プロンプト設定」から`/prompts`を開く。画面デザインは[design-prompt-dashboard-diff-prompt-settings.md](./design-prompt-dashboard-diff-prompt-settings.md)の依頼に基づく。
- **判断事項セクションの書式仕様（issue #234、唯一の定義）**: `needs-human-decision`を付与する最終応答には、プロデューサーが答えるべき判断事項を機械的に抽出できるよう、次の書式のセクションを含める。判断が不要な場合はセクションを出さない。`status:in-review`へ遷移する最終応答でも、承認前に判断してほしい事項があれば同じ書式で併記してよい（issue #324）。`final_message_instruction`（`agent_runner.AGENT_RUNNER_FINAL_MESSAGE_INSTRUCTION`）がAIへこの書式を指示し、ダッシュボードの`dashboard/src/lib/comment.ts`（`DECISION_POINTS_HEADING` / `extractDecisionPoints` / `cardDecisions`）が返信UIの引用領域、判断待ちカード（`DecisionCard`、issue #325）、レビュー待ちカード（`ReviewCard`、issue #324）でパースして番号付きで列挙する。カードでは、セクションが無い・書式に従っていない場合は従来の1行要約へフォールバックする（レビュー待ちカードでは後述の作業結果セクションも無い場合に限る）。
  ```
  **判断が必要な事項**
  1. 〇〇をA案／B案のどちらで進めるか
     - A案: …
     - B案: …
  2. PR #163をレビューし、問題なければマージする
  ```
  - 見出しは行全体を`**`で囲んだ固定文言`判断が必要な事項`（末尾の`:`/`：`、`##`等のMarkdown見出し記法は許容）。文言を変える場合は`agent_runner.py`・`comment.ts`・本節を同時に更新する。
  - 判断事項は行頭の`1.`形式の番号付きリスト、選択肢はその下にインデントした`-`箇条書き。セクションは、次の見出し行・番号付きでも箇条書きでもないインデント無しの行で終わる。コードブロック内の同名見出しは対象外。
  - セクションが無い・リストが空・書式に従っていないコメント（過去の最終応答を含む）、およびissue本文は抽出せず、従来どおりの引用表示にフォールバックする（判断事項を推測で補わない）。
  - 画面デザインは[design-prompt-dashboard-diff-decision-points.md](./design-prompt-dashboard-diff-decision-points.md)の依頼に基づく。
- **作業結果セクションの書式仕様（issue #324、唯一の定義）**: `status:in-review`へ遷移して終える最終応答には、CI・コードレビューの結果を機械的に抽出できるよう、次の書式のセクションを必ず含める。`final_message_instruction`がAIへこの書式を指示し、ダッシュボードの`dashboard/src/lib/comment.ts`（`WORK_REPORT_HEADING` / `extractWorkReport`）がレビュー待ちカード（`ReviewCard`）でパースして表示する。判断事項がある場合は、上記の判断事項セクションを併記してよい。
  ```
  **作業結果**
  - CI: 完了
  - レビュー: 指摘3件（対応済2件・未対応1件）
  ```
  - 見出しは行全体を`**`で囲んだ固定文言`作業結果`（末尾の`:`/`：`、`##`等のMarkdown見出し記法は許容）。文言を変える場合は`agent_runner.py`・`comment.ts`・本節を同時に更新する。
  - 各項目は見出し直後の`-`箇条書きで`<ラベル>: <値>`（全角コロン可、値のインラインコード記法は無視）。セクションは、項目の後の空行または箇条書きでない行で終わる。コードブロック内の同名見出しは対象外。
  - `CI`の値は`完了`（CIが正常終了した）または`未設定`（PRに該当するCIワークフローが無い）。正常終了してから報告する運用のため、失敗・実行中は想定しない。
  - `CI`の有無は、`gh pr checks`・`statusCheckRollup`のチェック件数ではなく、`.github/workflows/`のワークフロー定義（対象ブランチ・`paths`等の条件にPRが該当するか）で判断する（issue #350）。PR作成・push直後はCIが未開始でチェックが0件になるため、0件であることだけで`未設定`とは判断しない。`未設定`は該当するワークフローが存在しないことを確認できた場合に限り、該当するワークフローがある場合は最新コミットでの成功を確認してから`完了`とする。結果が出ていない間は`status:in-review`へ遷移せず、`status:in-progress`のまま`ci-wait`マーカー（[3-1](#3-1-起動パラメータ)）でCI完了待ちにする。確認できていない値を推測で書かない。なお`ci_watcher`は`statusCheckRollup`が空のPRを完了扱いで即座に再開させるため、再開後もチェック0件のままなら再度`ci-wait`にはせず（待機と再開の無限ループになるため）、原因を調べて分からなければ`needs-human-decision`へ遷移するよう指示している。
  - `レビュー`の値は`未実施`、または`指摘X件（対応済X件・未対応X件）`（括弧は半角可、区切りは`・`/`、`等を許容。指摘0件の場合のみ`指摘0件`だけの省略形も可）。対応済＋未対応が指摘件数と一致しない場合は読めないものとして扱う。未対応の指摘がある場合、その理由は最終応答の本文に書き、カードでは件数だけを示す。
  - 1項目でも読めない行は、その項目だけ表示しない。セクションが無い・CIとレビューのどちらも読めない場合は抽出せず、判断事項セクションも無ければ従来どおりの「AI」タグ付き要約にフォールバックする（推測で補わない）。
  - オーケストレータが依存するトークンではないため、`required_tokens`には含めない（判断事項セクションと同じ扱い）。`config/prompts.yaml`で`final_message_instruction`を上書き済みの環境には新しいデフォルトが反映されないため、プロンプト設定画面でデフォルトに戻すか、上書き済みの本文へ上記の書式指示を手動で追記する。
  - 画面デザインは[design-prompt-dashboard-diff-review-card.md](./design-prompt-dashboard-diff-review-card.md)の依頼に基づく。
- **将来拡張**: issue #148（モデルルーティング層）でモデルごとにプロンプトを出し分ける場合は、`prompts.yaml`のキー体系を拡張する（例: `models.<alias>.<key>`）。現状の`PromptSpec`・解決処理はキー単位のため拡張を妨げない。

## 4. モデルルーター設定設計

[アーキテクチャ設計書 5章](./architecture.md#5-モデルルーティング)の通り、自走タスク本体の実行手段（(A) Claude Code CLI直利用＋サブスクリプション／(B) LiteLLM Proxy経由の他モデル・ローカルLLM＋従量課金）はプロジェクトごとにユーザーが選択できる（issue #148・#174）。一方、ローカルLLMの補助的併用（コードレビュー支援・デバッグ調査の下調べ・日本語ドキュメント生成）は本節の実行手段選択とは独立しており、引き続きLiteLLM Proxyを経由せずAgent Runner（Claude Code CLI）が起動時に受け取る指示に従って自身で直接呼び出す構成のままとする。モデルの利用可否確認はMCP `ollama-client`でよいが、実際の生成呼び出しは後述の「手動ベンチマーク・本番経路共用ツール（`ollama_bench.py`）」節で説明する`ollama-bench`コマンド経由でOllama REST APIを直接呼び出す（issue #107、詳細は後述）。

### 実行手段の選択（自走タスク本体、issue #174）

- **プロジェクトごとのデフォルト設定**: [2-1](#2-1-対象リポジトリ一覧の管理)の`config/projects.yaml`に、プロジェクトエントリごとの実行手段設定（`execution_mode`: 既定は`claude_code`、`litellm_proxy`選択時はあわせて`litellm_model`にLiteLLM Proxy側のモデルエイリアス指定が必須。`orchestrator/orchestrator/config.py`の`Project`）を追加する（issue #176）。
  - **永続化API（issue #176、#175が依存）**: `PATCH /api/projects/{repo}/settings`（[2-2](#2-2-データ取得仕様ポーリング)・[2-3](#2-3-指示出しapi内部api)と同じ内部APIサーバー）。リクエストボディ`{"execution_mode": "claude_code" | "litellm_proxy", "litellm_model": "string（litellm_proxy時のみ必須。claude_code時に送られても無視する）"}`を受け取り、`config.update_project_execution_settings`で`config/projects.yaml`の対象エントリを書き換えたのち、レスポンスとして更新後の設定を`{"repo": ..., "execution_mode": ..., "litellm_model": ...}`で返す（200）。未登録リポジトリは404、バリデーションエラー（不正な`execution_mode`・`litellm_proxy`時の`litellm_model`欠落）は400。オーケストレータ再起動を待たず次回ディスパッチから反映されるよう、`server.py`はサーバー起動時に読み込み済みの`Project`インスタンス自体を書き換える（`projects`/`projects_by_repo`と`main.py`の`_make_dispatch_fn`が参照するインスタンスは同一オブジェクトのため、この変更は両方に反映される）。ダッシュボードのプロジェクト設定UI（issue #175）はこのAPIを呼び出す想定。
    - **並行更新時の一貫性**: `ThreadingHTTPServer`はリクエストごとに別スレッドで動くため、`execution_mode`・`litellm_model`の2フィールドを別々に代入すると、`DispatchQueue`のワーカースレッドが`run_agent_runner`経由で読む際に「新execution_mode・旧litellm_model」のような一時的に不整合な組み合わせを観測しうる。そのため`Project.replace_execution_settings`（書き込み）・`Project.snapshot_execution_settings`（読み込み）という2つのメソッドで両フィールドを常に`Project.execution_lock`（インスタンスごとの`threading.Lock`）配下で一組として読み書きする。また、`config.update_project_execution_settings`自体（`config/projects.yaml`全体を読み込んでから対象エントリのみ書き換えて丸ごと書き戻すread-modify-write）もモジュール内の`_PROJECTS_YAML_WRITE_LOCK`で直列化し、同時に届いた複数の`PATCH`リクエストが互いの変更を上書きして消す（lost update）事態を防ぐ。
- **issueコメントでの都度指示（構文確定、issue #176）**: ダッシュボードの自由記述指示（[2-3](#2-3-指示出しapi内部api)の`instruct`）またはGitHub issueへの直接コメントで、当該issueへの以降のディスパッチに限り実行手段をプロジェクトのデフォルトから一時的に変更できる。メッセージ本文中に独立した行として`/model claude_code`（(A)へ戻す）または`/model litellm:<LiteLLM Proxyのモデルエイリアス>`（(B)へ切り替える。例: `/model litellm:project-a-ollama-qwen`）を書く（`orchestrator/orchestrator/execution_mode.py`の`parse_override_directive`が`re.MULTILINE`で行頭一致を見るため、本文中の他の説明文とは干渉しない）。検出した都度上書き指定は`config/execution_overrides.json`（`.gitignore`対象、`session_store.py`の`config/sessions.json`と同様issue単位で保存する`execution_override_store.py`）に永続化され、以降のディスパッチ（`--resume`によるセッション再開を含む）でも同じ指定が使われ続ける。ディレクティブ行自体はAgent Runnerへ渡すプロンプト本文からは取り除く（`strip_override_directive`）。実行手段は「メッセージ中の都度指定 → issueに保存済みの都度上書き → プロジェクトのデフォルト設定」の優先順位で解決する（`resolve_execution_settings`）。
- **環境変数への反映**: 上記いずれの経路で決定された実行手段も、`run_agent_runner`が最終的に[3-1](#3-1-起動パラメータ)の`ANTHROPIC_BASE_URL`/`ANTHROPIC_AUTH_TOKEN`設定有無（`orchestrator/orchestrator/litellm_proxy.py`の`build_env_overrides`）に変換し、サブプロセス起動時の環境変数に適用する。(B)選択時はあわせて`claude -p --model <litellm_model>`でモデルエイリアスを明示する（LiteLLM Proxy側の`model_list`がこのエイリアス名でどのプロバイダ・モデルへ中継するかを解決する）。
- **LiteLLM Proxy疎通不能時のフォールバック（issue #176で確定）**: `run_agent_runner`はLiteLLM Proxyへディスパッチする前に軽量な死活確認（`GET /health/liveliness`、`litellm_proxy.is_healthy`）を行う。応答が無い場合は(A) Claude Code CLI直利用へ**自動フォールバック**し、その旨をissueコメントで通知したうえでそのまま実行を続行する（`needs-human-decision`へは倒さない）。LiteLLM Proxyは実行手段の選択肢の一つに過ぎずAgent Runnerの正しさを左右する要素ではないため、プロセスの一時的な不調で自走タスクの進行自体を止めない方針とする（CI完了待ちの自動再開・孤立in-progress検知等、インフラ的な不整合は極力自動復旧を優先する既存の設計思想を踏襲）。永続化済みの都度上書き・プロジェクト設定自体は変更しないため、次回ディスパッチでは改めてLiteLLM Proxyへの接続を試みる。
- **利用リミット到達時（issue #331）**: (A) Claude Code直利用で利用リミットに達した場合は、解除予定時刻を過ぎたら同じセッションで自動再開する。判断待ちカードから、解除を待たずにLiteLLMのモデルを選んで今すぐ再開することもできる（上記の都度指示を使う）。詳細は[3-5-1](#3-5-1-利用リミット解除時の自動再開issue-331)参照。

### LiteLLM Proxyの利用量計測（`usage_store.py`統合、issue #174）

- LiteLLM Proxyは[アーキテクチャ設計書 5章](./architecture.md#5-モデルルーティング)の通りネイティブ構成・DBなし運用とし、PostgreSQLは導入しない。
- カスタムコールバック（`orchestrator/orchestrator/litellm_callback.py`の`UsageStoreLogger`。`litellm.integrations.custom_logger.CustomLogger`を継承し、`config/litellm_config.yaml`の`litellm_settings.callbacks`に`orchestrator.litellm_callback.usage_store_logger`として登録する）がリクエスト完了イベントごとに呼び出され、モデル名・input/outputトークン数・コストを取得し、既存の`orchestrator/orchestrator/usage_store.py`の`record_usage`を直接呼び出して[2-2](#2-2-データ取得仕様ポーリング)の`usage_records`テーブル（`config/usage.db`）に記録する。これにより、実行手段(A)(B)いずれで実行されたAgent Runnerの利用量も同一テーブル・同一のダッシュボード表示（[要件定義書 2-1](./requirements.md#2-1-ダッシュボード表示項目)）に統合される。
- 予算上限のハード制限（到達時の自動ブロック）はDBなし運用のLiteLLM Proxyでは機能しない（起動時警告のみで素通りする）ため導入しない。[要件定義書 3-4](./requirements.md#3-4-コスト制約)の通り可視化のみを目的とする。
- **repo単位の利用量帰属方法（issue #176で確定）**: LiteLLM ProxyはDBなし運用のため、プロジェクトごとの仮想キー発行機能（`/key/generate`、LiteLLM側のDB依存機能）は使わない。単一の共有トークン（同一LAN内アクセスのみという既存のネットワーク境界に認証を委ね、`config/litellm_config.yaml`に`master_key`を設定しない運用。[6-2](#6-2-ネットワークアクセスの認証設計)と同じ考え方）ではAPIキー単位での「どのプロジェクトからのリクエストか」の区別ができないため、代わりに`config/litellm_config.yaml`の`model_list`エントリをプロジェクトごとに分け、各エントリの`model_info.repo`にリポジトリ名を埋め込む。`Project.litellm_model`にはこの`model_name`（プロジェクト固有のエイリアス）を設定し、`claude -p --model <litellm_model>`として渡すことで、コールバック側は`kwargs["litellm_params"]["model_info"]["repo"]`からrepoを解決できる。issue番号単位の帰属はこの仕組みでは得られない（1プロジェクトにつき1エイリアスのため、Claude Code CLIが`ANTHROPIC_BASE_URL`/`ANTHROPIC_AUTH_TOKEN`経由の接続でissue番号等の追加メタデータをリクエストに含める手段を持たない）。そのため`usage_records.issue_number`には実在しないissue番号`0`をセンチネル値として記録する（「プロジェクト単位で集計されたLiteLLM Proxy経由の利用量」であることを示す。列のNOT NULL制約は変更しないため、スキーマ移行は不要）。ダッシュボードの日次・モデル別集計（`usage_store.daily_model_usage`）はissue_numberを見ないため表示に影響しない。`model_info.repo`が解決できない場合（設定漏れ等）は`"unknown"`として記録する。
- **LiteLLM Proxy自体のネイティブ導入・常駐化（issue #176）**: `bin/litellm_proxy_start.sh`/`bin/litellm_proxy_stop.sh`で、オーケストレータ本体とは別の専用venv（`litellm_proxy/.venv`）に`pip install 'litellm[proxy]'`する（`litellm[proxy]`は依存が重く、オーケストレータ本体の`pyproject.toml`には追加しない。両者は別プロセス・別venvで動くネイティブ構成として分離する）。カスタムコールバックが`usage_store.py`をインポートできるよう、この専用venvへ`orchestrator`パッケージも`pip install -e`する。設定ファイルは`config/litellm_config.yaml`（`config/litellm_config.yaml.example`参照、`.gitignore`対象）。常時起動が必要なプロセスのため、オーケストレータ本体（`bin/start.sh`）と同様に`launchd`のper-user LaunchAgentとして常駐化できる（`dist/scripts/com.nosetech.producer-desk.litellm-proxy.plist.example`、`RunAtLoad`+`KeepAlive`。日次バックアップ等の定期実行タスク向け`StartCalendarInterval`とは異なる用途のため別ファイルとする）。配布パッケージ（[7章](#7-配布パッケージ化設計)、issue #110）へのtarball同梱・`dist/bin/`向けの起動スクリプト整備は本issueのスコープ外とし、将来必要になった時点で改めて対応する。

### compaction時のthinkingパラメータ非互換対策（issue #185）

execution_mode: litellm_proxyでOllamaのローカルモデルを実行手段として使っている場合、Agent Runnerのセッションが長くなりClaude Code CLIが自動コンテキスト圧縮（compaction）を行おうとすると、以下のエラーで即座に異常終了する不具合があった。

```
API Error: 400 litellm.BadRequestError: OllamaException -
{"error":"\"<model>\" does not support thinking"}.
```

**原因**: Claude Code CLIは`ANTHROPIC_BASE_URL`経由でLiteLLM Proxyの`/v1/messages`（Anthropic Messages API互換）エンドポイントを叩く。compaction実行時、CLIはこのリクエストに必ず拡張思考（`thinking`）パラメータを付与する。ところが`think`機能を持たないOllamaモデル（現状productor-deskで利用している`deepseek-coder-v2:16b`等はすべて該当）へこれをそのまま中継すると、Ollama自体（LiteLLMではなく）が上記400エラーを返す。compaction自体が失敗するとセッション全体が続行不能になり、実作業を行わないまま異常終了する。

**`litellm_settings.drop_params: true`では解決しない（実機検証済み）**: 対応方針の検討当初は`drop_params: true`が最有力候補だったが、実際にLiteLLM Proxyを起動し`/v1/messages`へ`thinking`付きリクエストを送って検証したところ、`drop_params: true`を設定しても同じ400エラーが再現した。理由は、`drop_params`が効くのは通常のchat/completions系リクエストが通る`litellm.utils.get_optional_params`のOpenAI形式パラメータ検証・ドロップ経路のみであり、`/v1/messages`エンドポイントの実装（LiteLLM側の`llms/anthropic/experimental_pass_through/messages/`、Anthropic Messages APIをそのまま他プロバイダへ中継する実験的機能）はこの経路を通らず、`thinking`パラメータを検証なしにOllamaへそのまま転送するため。

**実装した対策**: `orchestrator/orchestrator/litellm_callback.py`の`UsageStoreLogger`（既存の利用量記録コールバックと同一クラス。`config/litellm_config.yaml`の`litellm_settings.callbacks`への登録も既存のまま変更不要）に`async_pre_call_hook`（LiteLLM ProxyのCustomLoggerが提供する、モデル呼び出し前にリクエストデータを書き換えられるフック）を追加した。`call_type == "anthropic_messages"`（`/v1/messages`宛リクエスト）かつ、宛先モデルがOllama系プロバイダ（LiteLLM Proxyの`llm_router.get_model_list()`で解決した`litellm_params.model`が`ollama/`または`ollama_chat/`で始まる）の場合に限り、リクエストボディから`thinking`パラメータ自体を送信前に除去する（`_is_ollama_backed_model`）。OpenAI等、拡張思考に対応しうる他プロバイダ宛のリクエストは対象外とし、既存の拡張思考機能を損なわない。

**受け入れ条件の検証結果**: `litellm_proxy/.venv`の実LiteLLM Proxyを一時的な別ポート（4099）で起動し、本番と同じOllamaホスト（`http://192.168.10.121:11434`）・`deepseek-coder-v2:16b`に対して`thinking`付きの`/v1/messages`リクエストを送信する実機検証を行った。対策前は上記400エラーが再現し、`async_pre_call_hook`導入後は200 OKで応答することを確認した（Claude Code CLI自体を使ったcompaction再現ではなく、CLIがcompaction時に送るリクエストと同じ形のリクエストを直接送る形での検証）。

### compaction時のコンテキスト長超過エラーへの注意（`num_ctx`要設定）

上記の`thinking`パラメータ対策後も、Ollamaのローカルモデルでは以下のエラーでcompactionが失敗しセッションが異常終了する場合がある。

```
API Error: 400 litellm.BadRequestError: OllamaException -
{"error":"the prompt is longer than the context length currently available to the model;
shorten the prompt, adjust the context length in settings, or use a model with a longer context length"}
```

**原因**: LiteLLM経由でOllamaへ送るリクエストに`num_ctx`（コンテキストウィンドウサイズ）を明示指定しない場合、Ollama自体のデフォルト値**2048トークン**が使われる（`litellm.llms.ollama.chat.transformation.OllamaChatConfig`のフィールド定義・docstring参照）。Claude Code CLIのcompaction時プロンプトは会話履歴全体を含むため、モデル自体が対応する最大コンテキスト長に関わらず、この2048トークンの上限を容易に超過する。

**対策**: `config/litellm_config.yaml`の対象モデルの`litellm_params`に`num_ctx`を明示指定する（LiteLLM Routerは`litellm_params`配下の未知キーをそのまま完了APIへの追加パラメータとして転送するため、`OllamaChatConfig`が認識する`num_ctx`をyamlに書くだけで反映される）。

```yaml
litellm_params:
  model: ollama/deepseek-coder-v2:16b
  api_base: http://192.168.10.121:11434
  num_ctx: 32768  # 例。実機のVRAM/RAM容量に収まる範囲で要検証（大きすぎるとOOMの恐れ）
```

適切な値はOllamaホストのメモリ容量に依存するため、実機での動作検証（大きめの`num_ctx`でOOMが起きないか、実際にcompactionが成功するか）が必要。本節はconfig例・注意点のドキュメント化までにとどめ、実際の値決定・実機検証は別途行う。

### オーケストレータ側での会話量・ターン数上限によるセッションリセット（issue #189）

issue #185（上記）解決後も、より根深い構造的な問題が残っていることが実機調査で判明した。Claude Code CLIは`execution_mode: litellm_proxy`で使う未知のカスタムモデルのコンテキスト長を認識できず、セッションログに`[claude-code:unrecognized_model]`が出力される場合、auto-compaction（自動コンテキスト圧縮）の発火判断を実際のモデル容量ではなく既定の大容量モデル相当（約200Kトークン）を前提に行っているとみられる。一方、`--autocompact`（auto-compactionの閾値）はCLIの仕様上100k〜1Mトークンの範囲でしか設定できず、「モデルの実容量より手前でauto-compactionを発火させる」対策はドキュメント化されたCLIの仕組みでは実現不可能である（実機で`--autocompact 10000`を指定すると起動時に即エラーで拒否されることを確認済み）。

実際に異常終了した本番セッションは、compactionを試みた時点で既に約211,336トークン（Claude Code CLI自身の累計トークンカウント、セッションtranscriptの`cache_read_input_tokens`推移から確認）まで会話が伸びており、これはモデル自体のハード上限（`deepseek-coder-v2:16b`で163,840トークン、`ollama show`の`model_info["deepseek2.context_length"]`より確認）すら超えていた。つまり`num_ctx`（前節参照）をいくらに設定しても——たとえモデルのハード上限いっぱいにしても——このクラスの異常終了は防げない。CLIが「そろそろ圧縮しよう」と判断する頃には、モデルの絶対的な限界をとうに超えてしまっているためである。

**対応方針**: Claude Code CLI自身のauto-compactionに頼らず、オーケストレータ側でAgent Runner呼び出し1回ごとに会話量・ターン数を評価し、閾値を超えたら次回ディスパッチから新規セッションへ切り替える。

- **測定方法**: Claude Code CLIはセッションの会話全体を`~/.claude/projects/<cwdの`/`を`-`に置換したディレクトリ名>/<session-id>.jsonl`にNDJSON形式で保存している（issue #189の実機調査で実際に使った方法と同一）。`orchestrator/orchestrator/session_context_guard.py`の`read_latest_context_tokens`が、このファイルの最後のassistantメッセージの`usage`（`input_tokens + cache_creation_input_tokens + cache_read_input_tokens`）を読み、その時点でモデルへ送られている実際の文脈サイズを取得する。Agent Runner自身が返す最終`result`イベントの`usage`/`modelUsage`は当該invocation内で消費したトークンの累計（コスト計算用）であり、「今の会話サイズ」の直接測定にはならないため使わない。
  - これはClaude Code CLIの非公式な内部実装（ファイル形式・保存先パスの規則）に依存する連携であり、CLIのアップデートで変わりうる。ファイルの探索・パースに失敗した場合は例外を送出せず`None`を返し、トークンベースの判定はスキップしてターン数ベースの判定にフォールバックする（機能停止させない）。
- **ターン数**: `orchestrator/orchestrator/session_store.py`の`SessionState`が`session_id`と併せて`turn_count`（そのissueに対してAgent Runnerを呼び出した回数）を保持する。トークン測定に依存しない、モデル非依存のシンプルなフォールバック上限として使う。
- **設定**: `max_session_tokens`/`max_session_turns`（いずれも省略時は無制限）は、プロジェクト単位の`config/projects.yaml`ではなく、`num_ctx`と同じ`config/litellm_config.yaml`の`model_list[].model_info`に定義する（`config/litellm_config.yaml.example`参照）。「そのモデルがどれだけの会話量を扱えるか」という関心事は`num_ctx`と同一であり、1箇所にまとめることで両者の食い違いを防ぐ（`orchestrator/orchestrator/litellm_model_config.py`の`resolve_session_guard_settings`が、Agent Runnerに渡す`litellm_model`（model_listの`model_name`）をキーに`model_info`から読む。`model_info.repo`と同様、LiteLLM自体には転送されないオーケストレータ側の付加メタデータ）。`max_session_tokens`は`num_ctx`より余裕を持って小さい値にする（目安: num_ctxの7〜8割）。
- **リセットの実施方法**: 閾値超過を検知した回の完了処理（コメント投稿・ラベル遷移）は通常通り実行した上で、追加でリセットする旨を知らせるコメントを投稿し、`orchestrator/orchestrator/session_store.py`の`clear_session_state`で当該issueのセッション状態を削除する。次回ディスパッチは`get_session_state_fn`が`None`を返すため`resume=False`となり、Claude Code CLIは新規セッションとして起動する。会話履歴そのものは失われるが、直前の完了報告・リセット通知コメントがissueのコメント履歴として残るため、新規セッションはこれを読むことである程度の引き継ぎができる（「GitHub Issuesが正のデータストア」という既存方針、[CLAUDE.md「確定済みの設計判断」](../CLAUDE.md)とも整合する）。

### タスク種別ごとの推奨モデル

[要件定義書 2-5](./requirements.md#2-5-モデル選択方針)の調査結果（`research-log` [`local-llm-benchmark`](https://github.com/nosetech/research-log/blob/main/log/2026/08/local-llm-benchmark/README.md) / [`local-llm-benchmark-additional`](https://github.com/nosetech/research-log/blob/main/log/2026/08/local-llm-benchmark-additional/README.md)）に基づき、以下を論理的な対応表とする。プロジェクト側でローカルLLMの併用方針を書く際の参考情報であり、producer-deskの設定ファイルやAgent Runnerの共通指示文としては保持しない。

| タスク種別 | 推奨モデル | 選定理由 |
| --- | --- | --- |
| コードレビュー支援 | `deepseek-coder-v2:16b` | 検証6モデル中、指摘の網羅性・日本語安定性・実装可能な修正提案のバランスが最良 |
| デバッグ調査の下調べ | `deepseek-coder-v2:16b` | 原因特定と動作する修正コードの提示を両立できる唯一のモデル |
| 日本語ドキュメント生成 | `gemma2` | 中国語混入がなく日本語の一貫性が最も高い（未直接検証のため実運用開始時に品質を再確認する） |
| 上記以外・速度優先の簡易チェック | `qwen2.5-coder:7b` | VRAM内に収まる7B級モデルの中で最速（76〜79 tok/s帯） |

`granite-code:8b`（日本語出力が意味不明な単語の反復・スペイン語化に陥る）・`codestral:22b`（VRAM超過で4.6 tok/sまで速度低下）は不採用とする。

### 実装方針: Agent Runnerへのsystem prompt指示

- オーケストレータ（`orchestrator/orchestrator/agent_runner.py`）はモデル選択ロジックを持たず、補助用途のローカルLLM併用方針も共通のAgent Runner指示文（3-6）としては渡さない。どの作業でどのモデルを使うかはプロジェクトごとに異なるため、対象リポジトリの`CLAUDE.md`や作業指示に記載する（当初は`AGENT_RUNNER_LOCAL_LLM_INSTRUCTION`として上記対応表を毎回渡していたが、プロジェクトごとの方針であってproducer-deskが指示すべき内容ではないため廃止した）。上記の対応表は、プロジェクト側で方針を書く際の参考情報とする。
- 利用量を記録したい場合のため、`ollama-bench`の解決済み絶対パスは引き続き子プロセス（`claude -p`本体、およびそのBashツールが起動するシェル）の環境変数`OLLAMA_BENCH_PATH`として渡す。`ollama-bench`はオーケストレータ自身のvenvにのみインストールされたコンソールスクリプトで、Agent Runnerが担当するプロジェクトのworktree（producer-desk自身とは別リポジトリのことが多い）のPATHには存在しないため、バレのコマンド名では解決できない。絶対パスをプロンプト本文に埋め込む方式は、長いパスを複数回のBashツール呼び出しにまたがって書き写す必要があり写し間違いを誘発しやすいため採らず、環境変数経由とした（`_resolve_ollama_bench_path`が解決）。子プロセスのPATH自体は書き換えない（対象プロジェクト自身の`python`/`pytest`/`ruff`等をオーケストレータ側のものへ誤ってシャドーイングする恐れがあるため）。
- 補助用途のローカルLLM併用でも、自走タスク本体（コード変更そのもの）にはローカルLLMの出力をそのまま採用せず、Function Callingの信頼性が確認されているClaude Code自身が最終的な変更を行う（[要件定義書 2-5](./requirements.md#2-5-モデル選択方針)の方針を踏襲）。
- MCP `ollama-client`の`ollama_chat`は利用量メトリクスを返さず記録できないため、利用量を記録したいプロジェクトは、プロジェクト側の指示で生成呼び出しを次節の`ollama-bench --record`経由にさせる。記載例は[README.md](../README.md)の「補助モデル（MCP）の使用量を記録する」参照。

### 手動ベンチマーク・本番経路共用ツール（`ollama_bench.py`）

MCP `ollama-client`（サードパーティ`ollama-mcp`パッケージ）の`ollama_chat`ツールは、Ollama REST APIレスポンスから`message.content`のみを抽出して返す実装になっており、`prompt_eval_count`/`eval_count`/`total_duration`等のメトリクスを破棄する。そのため、MCP経由でAgent Runnerがローカルモデルを呼び出しても利用量を記録できない。

当初はモデル選定・性能検証を人間が手動で行う際の実測値取得専用ツールとして`orchestrator/orchestrator/ollama_bench.py`（`ollama-bench`コマンド、Ollama REST API `POST /api/chat`、`stream: false`を直接呼び出す。[アーキテクチャ設計書 5章](./architecture.md#5-モデルルーティング)参照）を追加した（issue #60）。issue #107で、Agent Runner本番経路のローカルLLM生成呼び出しもこのツールに一本化し、本番の利用量もダッシュボードに反映されるようにした。

- 接続先はOllama公式CLIと同じ環境変数`OLLAMA_HOST`（未設定時は`http://127.0.0.1:11434`）から解決する。`--host`引数で明示的に上書きもできる。
- `--record --repo <repo> --issue-number <n>`を付けると、計測結果（`model`・`input_tokens`・`output_tokens`・`duration_seconds`）を[2-2](#2-2-データ取得仕様ポーリング)の`usage_store.py`経由で`config/usage.db`に統合して記録する。Claude Code実行分の記録では`duration_seconds`は常に`None`になる（Agent Runnerの実行結果JSONには処理時間が含まれないため）。
- `--format json`を付けると、Ollama REST APIに構造化JSON出力を要求する（コードレビュー支援等でJSON形式のレビュー結果を受け取りたい場合に使う。任意）。
- Agent Runner本番経路でも、`--record --repo <repo> --issue-number <n>`付きで呼び出させるかどうかはプロジェクト側の指示に委ねる（共通のAgent Runner指示文には含めない）。オーケストレータのポーリングループ自体からは呼び出さない（呼び出すのはあくまでAgent Runner=Claude Code CLIプロセス自身）。

### ローカルLLM活用状況の可視化（issue #86）

`ollama-bench --record`はローカルLLMの生成呼び出し自体の実測値（トークン数・処理時間）を記録するが、これはAgent Runnerが実際にローカルLLMを呼び出した場合にしか記録されない。「呼び出すかどうかをAgent Runnerが判断した結果」そのもの（使った／使わなかった、使わなかった場合はなぜか）は、issueコメントからもDBからも別途観測できるようにする。

- **報告ルール**: 共通のAgent Runner指示文（3-6）としては、このマーカーの出力を指示しない。ローカルLLMの併用方針と使用状況の報告は、プロジェクト側の`CLAUDE.md`や作業指示で行う（記載例は[README.md](../README.md)の「補助モデル（MCP）の使用量を記録する」参照）。報告を求める場合、セッション終了時の最終応答（3-3の通りissueコメントとして投稿される）に、以下の両方を含めさせる。
  - 人間向け: 「## ローカルLLM活用」という見出しの下に、使用した場合はタスク種別・モデル名・簡単な用途を、使用しなかった場合はその理由を自然文で記載する。
  - 機械可読: 同見出しの直後にHTMLコメントとして次の形式のマーカーを埋め込む（前後を空行で区切る。[2-3共通仕様](#共通仕様)の`BOT_COMMENT_MARKER`と同様、レンダリングされない）。

    ```
    <!-- producer-desk:local-llm-usage
    {"used": true, "model": "deepseek-coder-v2:16b", "task_type": "code_review_support", "note": "..."}
    -->
    ```

    使用しなかった場合は`{"used": false, "reason": "..."}`。
- **オーケストレータ側のパース**: `agent_runner.py`の`_extract_local_llm_usage_report`が、最終応答（`result`）から上記マーカーを正規表現で抽出しJSONとしてパースする。`_extract_usage_records`（[2-2](#2-2-データ取得仕様ポーリング)）と並ぶ形で`run_agent_runner`から呼び出す。マーカーが存在しない・JSONとしてパースできない場合は例外を送出せず記録をスキップする。この仕組みはAIが指示通りマーカーを埋め込むことに依存しており、issue #78・#82・#84で確認された「AIがsystem prompt指示の実行を忘れる」リスクと同種の限界がある。MCPサーバー側でのサーバーサイドロギング等による完全な保証は将来課題とし、まずは自己申告ベースでの可視化から始める。
- **DBスキーマ**: `usage_store.py`に`usage_records`とは別テーブル`local_llm_usage_reports`（列: `id`・`recorded_at`・`repo`・`issue_number`・`used`・`model`（NULL可）・`task_type`（NULL可）・`note_or_reason`）を追加し、`record_local_llm_usage_report(...)`で書き込む。トークン数の実測ではなく「使ったかどうか」の自己申告という性質が`usage_records`と異なるため、既存テーブルへの列追加ではなく別テーブルとした（この変更で`config/usage.db`の`SCHEMA_VERSION`を2へ更新。`dist/scripts/migrate.sh`の`EXPECTED_USAGE_DB_SCHEMA_VERSION`も同期させた）。既存列の変更を伴わない非破壊的な追加のため、version=1（本変更より前に作成された既存DB）は`_connect()`が初回接続時に自動でversion 2へ引き上げる（`current_version in (0, 1)`の分岐）。`migrate.sh`側もversion 1のDBをコピー可能と判定するよう対応済みバージョンに1を含めている。
- **振り返り用の集計**: `local_llm_usage_summary(days=...)`が、期間内の使用有無・モデル・タスク種別別の件数を集計して返す。ダッシュボードへの表示は本issueのスコープ外とし、まずはDBで参照可能にすることを優先する。

## 5. 通知・承認フロー詳細設計

### 5-1. Slack設定手順

1. Slackワークスペースで通知用チャンネルを作成し、Incoming Webhookアプリを追加してWebhook URLを発行する。
2. Webhook URLはオーケストレータの設定（環境変数 `SLACK_WEBHOOK_URL` またはローカルのsecretsファイル）に保存する。リポジトリにはコミットしない。

### 5-2. メッセージフォーマット

判断待ち（`needs-human-decision`）が新規発生した際、以下の内容でWebhook POSTする。

```json
{
  "text": ":bell: 判断待ちが発生しました\n*リポジトリ*: nosetech/project-a\n*issue*: #12 ログイン機能のAPI設計について\nhttps://github.com/nosetech/project-a/issues/12"
}
```

レビュー待ち（`status:in-review`）が新規発生した際も、同様に以下の内容でWebhook POSTする（issue #38で、Agent Runnerがレビュー待ちにした際に通知が来ない旨の報告を受けて追加。`orchestrator/orchestrator/slack_notifier.py`の`ReviewNotifier`）。

```json
{
  "text": ":mag: レビュー待ちになりました\n*リポジトリ*: nosetech/project-a\n*issue*: #38 ブラウザエラーの調査・対応\nhttps://github.com/nosetech/project-a/issues/38"
}
```

起動時点で既に`needs-human-decision`・`status:in-review`のissueは「既知」として扱い通知しない（[2-3「共通仕様」](#2-3-指示出しapi内部api)のコメント検知と同様、オーケストレータ再起動のたびに既存の判断待ち・レビュー待ちを再通知しないための方針）。以降のポーリングで新規に判断待ち・レビュー待ちになったissueのみを、それぞれ独立に（`DecisionNotifier`・`ReviewNotifier`として）通知する。`SLACK_WEBHOOK_URL`が未設定の場合は通知処理をスキップする（起動失敗にはしない）。

AI計画ジョブ（issue #299）が`succeeded`または`failed`になった時点でも、同じWebhookへ通知する（[2-3 AIによる計画作成](#2-3-指示出しapi内部api)）。

```json
{
  "text": ":white_check_mark: AI計画が完成しました（確認待ち）\n*プロジェクト*: nosetech/project-a（inbox #5）\n*依頼内容*: ログイン画面のエラー表示を直したい…\n*結果*: 成功\n<DASHBOARD_URL>"
}
```

失敗時は`:warning: AI計画の作成に失敗しました`、`*結果*: 失敗（timeout: タイムアウト）`のように種別（`parse` / `timeout` / `limit` / `interrupted` / `failed`）を含める。ジョブ1件の完了ごとに1回だけ送る（修正指示による再生成の完了・失敗も同様）。ダッシュボードへの導線は環境変数`DASHBOARD_URL`があればそのURL、無ければ「ダッシュボードのissue一覧（inbox）で確認してください」の文言。読み取り専用モードでは通知しない。

### 5-2a. ポーリング異常の通知とヘルスチェック（issue #279）

ポーリングループ自身の最終成功時刻・連続失敗回数を、`server._refresh_store`由来の`last_polled_at`とは別に保持する（`orchestrator/polling_health.py`）。

- 連続3回失敗（`config/projects.yaml`の`polling_failure_alert_threshold`で変更可、issue #360。`gh issue list`の一過性エラーのリトライ（[2-2](#2-2-データ取得仕様ポーリング)）で回復した場合は失敗に数えない）、または最終成功からポーリング間隔の3倍（下限15分）以上経過（停滞）した場合、Slackに1回だけ通知する。同一障害中は再通知せず、復旧時に復旧通知を1回送る
- 停滞はポーリングスレッドとは別の監視スレッドが60秒ごとに評価するため、ポーリングが完全に止まっても検知できる
- `GET /api/health` が `polling.{last_success_at, consecutive_failures, last_error, seconds_since_last_success, stalled}` を返す
- `gh`等の外部コマンドが失敗した場合（`CalledProcessError`/`TimeoutExpired`）、`orchestrator.log`にトレースバックとは別にコマンド・終了コード・`stderr`/`stdout`（各2000文字で切り詰め、トークン類はマスク）を「外部コマンドの失敗詳細」として出力する。`last_error`（Slack通知の「最終エラー」にも載る）にも同じ情報を各500文字までに切り詰めて含める（issue #354、`orchestrator/process_errors.py`）

### 5-3. ダッシュボードからの指示出し操作の内部処理フロー

**承認・自由記述（既存issueへの指示）**

1. プロデューサーがダッシュボードで対象issueの「承認」ボタン（押下後Yes/No確認。判断待ちカードには無く、レビュー待ちカードのみ。issue #325）、または自由記述の指示入力欄からメッセージを送信する。
2. ダッシュボードが[2-3](#2-3-指示出しapi内部api)の内部API（`action: "approve" | "instruct"`）にリクエストを送信する。
3. オーケストレータが対象issueの現在のラベルを取得する（[1章](#1-データモデル状態遷移設計)の冪等フロー）。
4. `gh api` 経由でissueに定型コメント（承認）または自由記述メッセージ（instruct）を投稿する。
5. [1章「自由記述指示によるラベル遷移ルール」](#自由記述指示によるラベル遷移ルール)に従いラベルを更新し、対象プロジェクトが実行中でなければ[3章](#3-agent-runner連携設計)のAgent Runnerディスパッチを即時実行、実行中なら[2-3「プロジェクト単位のディスパッチキュー」](#プロジェクト単位のディスパッチキュー)に追加する。
6. 上記が成功した直後、レスポンスを返す前に[2-2「指示出し操作直後の同期更新」](#2-2-データ取得仕様ポーリング)の通り`poll_once`を同期実行し、`GET /api/state`が返すキャッシュを最新化する（issue #70）。
7. 処理結果をダッシュボードのレスポンスとして返す。ダッシュボード側はこのレスポンス到達後に`GET /api/state`を再取得し、その完了を待ってから対象カードの「承認」「返信」ボタンを再度操作可能に戻す。これにより、6で最新化済みの一覧が反映されるまでは同一issueへの二重操作ができない。

**排他制御の粒度と並行操作（issue #212）**: 承認・返信・新規作成の実行中でも、別プロジェクト・別issueへの操作は互いにブロックしない。

- オーケストレータ: `ThreadingHTTPServer`がリクエストごとに別スレッドで処理し、排他はrepo+issue単位のin-flightロック（同一issueへの二重操作のみ409で拒否、issue #111）とプロジェクト単位の実行ロックに限定する。プロセス全体で共有するロックで別プロジェクトの処理を待たせない。
- ダッシュボード: 操作はissue単位のバックグラウンドジョブとして実行する。承認の確認ダイアログ・返信/新規作成パネルは送信押下で即座に閉じ、段階進捗・失敗は対象カード（カードを持たない新規作成・返信はヘッダーの処理状況ピル）にissueごとに表示する。失敗時はToastで対象issueを示し、カード/ポップオーバーの「再試行」から再実行できる。同一issueに実行中・失敗中のジョブがある間のみ、そのissueの承認・返信を無効化する。
- マイルストーン・ラベルの変更（個別編集・一括操作、issue #364）も同じ方式のバックグラウンドジョブとして実行し、実行中も他のプロジェクト・他のissueを操作できる。
  - 「適用」を押すと個別編集ポップオーバーはすぐ閉じ、一括操作は対象の選択を解除する。ジョブのキーは、対象が1件ならissue単位（`repo#番号`）、複数件なら操作ごとに一意なキーで、対象issue番号をジョブが持つ。対象に実行中・失敗中のジョブがあるissueが1件でも含まれる場合は開始せず、Toastで知らせる。
  - 実行中・失敗中のissueは、行・カードのマイルストーン/ラベル表示に「変更中…」「変更に失敗」を出し、そのissueのメタ編集を無効化する。ダッシュボードの判断待ち・レビュー待ちカードに対象issueがある場合は、カードの操作を無効化するだけで、進捗・再試行はカードに出さない。ジョブはヘッダーの処理状況ピルに表示し、失敗（部分失敗・全件失敗・通信エラー・読み取り専用モードの403）はそこから再試行・破棄する。
  - 部分失敗は成功分を反映したうえで、失敗分だけを対象にジョブが残る（再試行は失敗分のみ。成功したissueは他の操作ができる）。プロジェクト名と件数を含む警告Toastを出す。失敗した行のエラー印はアプリ全体の状態として持つため、別プロジェクトに切り替えて戻っても、ジョブを破棄した後も残る（破棄後は選択解除・`Esc`で消せる。ジョブが残っている間は消えない）。通信エラー（タイムアウト等）は一部が反映された可能性があるため、失敗時も一覧を取り直す。
  - 完了後はissue一覧キャッシュを破棄し、表示中の一覧を取り直す（issue #352）。

対象issueが`status:in-review`の状態で「承認」した場合はこのフローに乗らず、[2-3「既存issueへの指示」](#既存issueへの指示)記載の通り紐づくPRのsquash merge・issueクローズ・`status:closed`へのラベル遷移・headブランチ削除のみを行う特別処理となる（コメント投稿・Agent Runnerディスパッチは行わない）。この場合も上記6・7の同期更新・再取得完了待ちは同様に適用される。

**新規タスク（新規issue）の作成**

1. プロデューサーがダッシュボードでプロジェクトを選択し、タイトルと自由記述のプロンプトを入力、即時着手／todo登録を選んで送信する。
2. ダッシュボードが[2-3](#2-3-指示出しapi内部api)の新規issue作成APIにリクエストを送信する。
3. オーケストレータが `gh api` 経由でissueを作成し、`status:todo` ラベルを付与する。
4. `dispatch: "immediate"` の場合、対象プロジェクトが実行中でなければ即時ディスパッチ、実行中ならキューに追加する（ラベルは `status:in-progress` に更新）。`dispatch: "queued"` の場合はここで終了する。
5. 上記が成功した直後、レスポンスを返す前に[2-2「指示出し操作直後の同期更新」](#2-2-データ取得仕様ポーリング)の通り`poll_once`を同期実行し、`GET /api/state`が返すキャッシュを最新化する（issue #70）。
6. 処理結果をダッシュボードのレスポンスとして返す。ダッシュボード側はこのレスポンス到達後に`GET /api/state`を再取得し、UIのプロジェクト状況に新規タスク作成を反映する。

## 6. 権限・セキュリティ設計

### 6-1. Agent Runnerのサンドボックス・権限設定

- `claude -p` 起動時に `--dangerously-skip-permissions` フラグを付与し、worktreeディレクトリ内でのフル自動実行を許可する（[アーキテクチャ設計書 7章](./architecture.md#7-権限管理安全対策)）。
- 設定ファイル（`.claude/settings.json`）による権限モード指定は行わず、起動コマンドを見れば挙動が一目瞭然になるようにする。

### 6-2. ネットワークアクセスの認証設計

- アプリケーションレベルの追加認証（Basic認証等）は設けない。
- **MVPでは同一LAN内からのアクセスのみ**を前提とする。ダッシュボード（Next.js）の待受プロセスは、0.0.0.0ではなく**LANインターフェースのIPにのみbind**する（`next dev`/`next start` の `--hostname <lan-ip>` オプション。`npm run dev:lan`/`npm run start:lan`、環境変数 `LAN_IP` に自機のLAN IPを設定して使う）。これにより、同一LANの外からは到達不能にする。
- オーケストレータの内部API（`GET /api/state` 等）は、ダッシュボードのRoute Handlerが**同一マシン上でサーバーサイドから**呼び出す構成（[2-2](#2-2-データ取得仕様ポーリング)参照。ブラウザから直接呼び出すことはない）のため、ネットワークインターフェースに公開する必要が無い。オーケストレータの待受プロセスは`127.0.0.1`（ループバック）にのみbindしたままとする。
- **外出先からのアクセス（Tailscale経由、issue #29）**: ダッシュボードのbind先をTailscaleインターフェースIPに切り替える（`--hostname <tailscale-ip>`、`npm run dev:tailscale`/`npm run start:tailscale`、環境変数 `TAILSCALE_IP`）。`bin/start.sh`（開発用・配布用とも）は `TAILSCALE_IP` が設定されていればそのIPでdashboardをbindする。`next start --hostname`は1アドレスのみ指定可能なため、`LAN_IP`と`TAILSCALE_IP`の同時指定は起動時エラーとする（両方から到達させたい場合は両方未設定にして全インターフェース待ち受けとする）。Tailscaleのネットワーク境界（tailnetに参加した端末のみ到達可能）で保護し、アプリレベルの追加認証は引き続き設けない。オーケストレータは`127.0.0.1`のままでよい。

**Tailscaleのセットアップ（ユーザー作業）**

1. 自機（dashboardを起動するマシン）と外出先で使う端末（スマートフォン等）の両方にTailscaleをインストールし、同一のtailnetにログインする。
2. 自機のTailscale IPを確認する（`tailscale ip -4`。`100.x.y.z`形式）。

**起動手順**

```bash
TAILSCALE_IP=$(tailscale ip -4) ./bin/start.sh
```

**アクセス確認手順**

1. 自機側: `curl -I http://<TAILSCALE_IP>:3000` がHTTP 200系を返すことを確認する。
2. 同一LAN内の別端末（Wi-Fi接続）から `http://<TAILSCALE_IP>:3000` を開き、ダッシュボードが表示されることを確認する（Tailscaleアプリを起動しておくこと）。
3. 外出先（モバイル回線等、自機と別ネットワーク）の端末でTailscaleに接続した状態で `http://<TAILSCALE_IP>:3000` を開き、ダッシュボードが表示され、判断待ち一覧の更新・承認操作ができることを確認する。
4. Tailscale未接続の端末からは到達できないことを確認する。


## 7. 配布パッケージ化設計

対応issue: [#110](https://github.com/nosetech/producer-desk/issues/110)

git cloneに依存せず、必要なファイルだけを配布し好きなディレクトリに展開して実行できるようにする。Dockerを使わないMVP方針・Homebrew/pipネイティブ構成という確定済み設計判断（[アーキテクチャ設計書](./architecture.md)）と整合する形で、**GitHub Releasesへのtarball添付**を採用する。

### 配布物の構成

- **dashboard**: `next.config.ts`の`output: "standalone"`でビルドし、`.next/standalone`（`server.js`＋最小限のnode_modulesサブセット）に`.next/static`・`public/`を同梱する。配布先では`npm install`不要、`node server.js`のみで起動できる
- **orchestrator**: `python -m build --wheel`で生成したwheelを配布する。依存が`PyYAML`・`setproctitle`（issue #332）のみのため、配布先では`pip install <wheel>`のみで済む
- リポジトリ直下の`dist/`ディレクトリに、配布レイアウト専用の`bin/start.sh`・`bin/stop.sh`・`config/projects.yaml.example`・`.env.example`（`SLACK_WEBHOOK_URL`・`ORCHESTRATOR_PORT`・`ORCHESTRATOR_URL`・`DASHBOARD_PORT`・`LAN_IP`。展開先ルートに`.env`を作成すると`bin/start.sh`が起動時に読み込む）・`scripts/`（`backup_usage_db.sh`・launchd plistサンプル）・`SETUP.md`（エンドユーザー向けセットアップ手順書）を用意する。開発用の`bin/start.sh`（git clone・`npm ci`・editable install前提、`orchestrator/.env`・`dashboard/.env`に分かれている）とは別物で、tarball展開後のディレクトリレイアウト（`dashboard/server.js`・`orchestrator/dist/*.whl`が展開先直下に並ぶ構成）に合わせて起動ロジックを書き換え、`.env`もルート直下の単一ファイルに統合している。dashboardのサーバーサイドAPIプロキシ（`dashboard/src/lib/orchestrator.ts`）が接続先として参照する`ORCHESTRATOR_URL`は、`.env`で明示指定しない限り両`bin/start.sh`が`ORCHESTRATOR_PORT`確定後に`http://127.0.0.1:${ORCHESTRATOR_PORT}`として自動導出・exportする（issue #137）
- **個別起動・停止スクリプト（issue #326）**: thoth等、プロセスごとに起動・停止するアプリ管理ツールから操作できるよう、一括の`bin/start.sh`・`bin/stop.sh`とは別に`backend_start.sh`/`backend_stop.sh`（orchestrator）・`frontend_start.sh`/`frontend_stop.sh`（dashboard）を`bin/`（開発用）・`dist/bin/`（配布用）の双方に置く。一括の`start.sh`は`backend_start.sh`→`frontend_start.sh`の順、`stop.sh`は`frontend_stop.sh`→`backend_stop.sh`の順で個別スクリプトを呼び出すだけの構成とし（`stop.sh`は片方が失敗してももう片方の停止を試み、いずれか失敗で非0終了）、共通処理は新規の`proc.sh`（各`bin/`直下）にまとめた。起動スクリプトは一括と同じくバックグラウンドで起動して即終了する（フォアグラウンド常駐ではない）。PIDファイル（`logs/{orchestrator,dashboard}.pid`）・ログ・環境変数は一括と同一で、一括と個別を混在して停止できる。未起動時のstopは一括と同じく非0終了。開発版`frontend_start.sh`のみ`SKIP_BUILD=1`で`npm ci`・ビルドを省略できる。配布版はlaunchd（`service.sh`）登録中は`start.sh`と同様に併用不可。
- **Node.jsバージョン確認（issue #367）**: dashboardの実行にはNode.js 20以降が必要（Next.js 15は18.18以降だが、README等の前提・CIに合わせて20以降とする）。`PATH`上に古いNode（例: `/usr/local/bin/node`のv18.16.0）が先に解決されると、`npm run build`（`next build`）の段階で分かりにくいエラーになるため、開発版`bin/frontend_start.sh`は`npm ci`・ビルドの前に、配布版`dist/bin/frontend_start.sh`と`service.sh run dashboard`（launchd）は`node server.js`の前に、`require_node_version`（開発版は`bin/proc.sh`、配布版は`dist/bin/lib.sh`）で`PATH`上の`node`のメジャーバージョンを確認する。満たさない場合は、検出した`node`のパス・バージョンと対処を示して非0終了する（`SKIP_BUILD=1`でも確認する）。要件は`dashboard/package.json`の`engines.node`と、ルートの`.node-version`（nodenv/nvm/fnm等が参照）にも記載し、`REQUIRED_NODE_MAJOR`と揃える。
- **ps上のプロセス名（issue #332）**: 同一ホストの他のNext.jsアプリ（`next-server (v...)`）・Pythonプロセスと`ps`で判別できるよう、dashboardは環境変数`DASHBOARD_PROCESS_NAME`（既定`producer-desk-dashboard`）、orchestratorは`ORCHESTRATOR_PROCESS_NAME`（既定`producer-desk-orchestrator`）でプロセス名を指定できる（`dashboard/.env`・`orchestrator/.env`に記載可能。空文字なら上書きせず従来名のまま）。dashboardはNext.jsが起動後に`process.title`を固定値へ書き換えるため、開発用`bin/frontend_start.sh`が`NODE_OPTIONS="--require bin/set_process_title.cjs"`（既存の`NODE_OPTIONS`には追記）と`PROCESS_TITLE`を渡し、事前読み込みスクリプトが`process.title`を設定したうえでsetterを無効化して上書きを防ぐ（`NODE_OPTIONS`を継承するworker等の子プロセスも同名になる）。orchestratorは`main()`冒頭（`configure_logging()`直後）で`setproctitle`により設定し、未インストール時は警告ログのみで起動を継続する（`orchestrator/orchestrator/process_title.py`。Agent Runnerが起動する`claude -p`は対象外）。`bin/dev_instance.sh`の確認用インスタンスは末尾に`-dev`を付けて運用インスタンスと区別する。macOSではプロセス名を書き換えると`ps eww`からそのプロセスの環境変数が見えなくなるため、`dev_instance.sh`は本体をexecせずラッパープロセスの子として起動し、目印環境変数を確認する記録上のPID（=PGID）は名前を変えないラッパー側にしている。停止は従来どおりPIDファイル・記録したPGIDで行い、プロセス名では探さない。配布版（`dist/bin/frontend_start.sh`）のdashboard（`node server.js`）も同じ事前読み込みスクリプトで設定するが、`NODE_OPTIONS`ではなく`node --require <set_process_title.cjs> server.js`とコマンドライン引数で渡す。macOSでは`process.title`に使える長さが元のargvの長さ（`node server.js`は14バイト）に限られ、超えるとargv間のNULが潰れて`ps`にプロセスの環境変数（`SLACK`トークン等のsecrets）が引数として表示されてしまうため、`--require`でargvを十分長くしている
- `docs/`・`CLAUDE.md`・`.claude/`・`tests/`・`.github/`はproducer-deskを**開発する**ための資材のため配布物に含めない

### `orchestrator`のインストール形態非依存化

`orchestrator/orchestrator/config.py`の`REPO_ROOT`は、従来`Path(__file__).resolve().parents[2]`（ソースツリー上のファイル位置からの逆算）で決定していた。これはeditable install（`pip install -e .`、開発時のgit clone運用）でのみ正しく動作し、wheelインストールではパッケージが`site-packages/orchestrator/`直下にフラットに配置されるため誤ったパスを指してしまう。`orchestrator/pyproject.toml`の有無でインストール形態を判定し、wheelインストール時はカレントディレクトリ（配布物のルートディレクトリで起動する前提）にフォールバックするよう変更した（`_detect_repo_root()`）。`config/projects.yaml`・`config/sessions.json`・`config/usage.db`・`logs/`のデフォルトパスは全てこの`REPO_ROOT`を起点にしているため、この修正により配布先でも`dist/bin/start.sh`が展開先ルートで`orchestrator`コマンドを実行するだけで正しく動作する。

### `.github/workflows/release.yml`

セマンティックバージョンタグ（`v*.*.*`）のpushでのみ起動する（`pull_request`・`workflow_dispatch`トリガーは持たない）。タグのバージョンと`orchestrator/pyproject.toml`・`dashboard/package.json`の`version`が一致することを検証する`validate-version`ジョブを経て、`dashboard`・`orchestrator`それぞれで既存CI（`dashboard-ci.yml`/`orchestrator-ci.yml`）相当のformat/lint/test/typecheckを再実行した上でビルドし、`package-and-release`ジョブが`dist/`の内容とビルド成果物を1つのtarball（`producer-desk-<version>.tar.gz`）にまとめて`gh release create`でアセット添付する。リリースノート本文には`--generate-notes`（マージ済みPRベースの自動生成）は使わず、タグが指す`master`上のコミット本文（release-prepareスキルが作成し前バージョンからの変更点サマリを含む、後述）をそのまま採用する（生成ロジックの二重化を避けるため）。同一タグへのリリース再実行は非対応（タグ・リリースの手動削除が必要）。

### リリース準備（`.claude/skills/release-prepare`）

タグを打つ前段として、バージョン番号の確定（`orchestrator/pyproject.toml`・`dashboard/package.json`の`version`更新）と`develop`→`master`のプルリクエスト作成を補助するSKILL。**`master`へのマージ・タグ付け（`git tag vX.Y.Z` → push）は人間が最終承認した上で行い、本SKILLの範囲では実施しない**（`master`への直接コミット禁止というブランチ運用ルールと整合させるため、あくまでPR経由の変更に限定する）。マージ後、`master`上のマージコミットにタグを打つことで`release.yml`が起動する。コミットメッセージはタイトル`vX.Y.Z リリース`・本文に`git describe --tags --abbrev=0`で特定した前バージョンからの変更点サマリという形式に統一しており、このメッセージがsquash mergeでそのまま`master`に刻まれ、`release.yml`のリリースノート本文としても再利用される。

### 前提・注意点

- Node.js／Python 3.11以降／`gh` CLI／Claude Code CLI（サブスクリプション認証）は引き続きOS側の前提としてユーザー自身にインストールしてもらう（Docker不使用の方針上、tarballに同梱できない）
- Homebrew formula化も選択肢にあるが、公開tap運用のオーバーヘッドに見合うほどの配布規模（不特定多数への公開）ではないため、まずはGitHub Releasesのtarballで十分と判断した

### バージョンアップ時のユーザー状態ファイル移行（`dist/scripts/migrate.sh`）

対応issue: [#155](https://github.com/nosetech/producer-desk/issues/155)

tarballを新バージョンの別ディレクトリに展開する運用のため、旧展開先に蓄積したtarball非同梱・ユーザー固有の状態ファイル（`config/projects.yaml`・`config/usage.db`・`config/sessions.json`・`config/snippets.yaml`・`config/prompts.yaml`・`config/execution_overrides.json`・`config/litellm_config.yaml`・`.env`・`logs/`）は、展開のたびに手動でコピーする必要があった。`add_project.sh`/`_add_project_entry.py`と同様の構成で`dist/scripts/migrate.sh`（単体のbashスクリプト、追加依存なし）を用意し、旧展開先ディレクトリを引数に取って新展開先（カレントディレクトリ）へコピーする。

- **対象ファイルと検証**: `config/projects.yaml`はPyYAMLが利用可能な場合にYAMLとしてパース可能か検証、`config/sessions.json`は標準ライブラリの`json`でパース可能か検証してからコピーする（不正な場合は移行を中止）。ダッシュボード等で作成・編集される`config/snippets.yaml`（定型文、issue #323）・`config/prompts.yaml`（プロンプトの上書き分、issue #149）・`config/litellm_config.yaml`（LiteLLM Proxy設定）は`projects.yaml`と同じYAML検証、`config/execution_overrides.json`（issueごとの実行手段の都度上書き、issue #176）は`sessions.json`と同じJSON検証を経てコピーする（issue #358で追加）。YAML/JSONの検証はいずれのファイルのコピーよりも前にまとめて行い、1つでも不正なら何もコピーせずに中止する。`.env`はそのままコピー。`logs/`は必須ではないため`--with-logs`指定時のみ対象
- **対象外のファイル**: `config/plan_jobs.json`（AI計画ジョブ、issue #299）は承認（issue登録）または破棄されるまでの一時データで、新バージョン起動時に実行中だったジョブは中断扱いになるため引き継がない。未承認の計画がある場合は、旧バージョンで承認・破棄してから移行する。`config/media_uploads/`（添付の一時保存先、issue #301）も送信までの一時ファイルのため対象外
- **`config/usage.db`のスキーマバージョニング**: `orchestrator/orchestrator/usage_store.py`にSQLiteの`PRAGMA user_version`を使った最小限のスキーマバージョン管理（`SCHEMA_VERSION`定数）を導入した。新規作成時・スキーマバージョン管理導入以前に作成されたDB（`user_version`が未設定=0）ではバージョンを書き込むだけで通す一方、`SCHEMA_VERSION`と異なる値が設定されている場合は`_connect()`が`RuntimeError`で処理を止める。`migrate.sh`側も独立した定数`EXPECTED_USAGE_DB_SCHEMA_VERSION`を持ち、コピー前に`PRAGMA user_version`を比較して不一致なら自動移行せずエラーで停止する（将来テーブル定義を変更する際は、`usage_store.py`の`SCHEMA_VERSION`と`migrate.sh`の`EXPECTED_USAGE_DB_SCHEMA_VERSION`を両方インクリメントし、`_connect()`に変換ロジックを追加する運用を想定。現時点ではスキーマ変更の予定が無いため、フルのマイグレーションフレームワークは導入せず、この最小限の枠組みに留めている）。コピー自体は`sqlite3 <src> ".backup '<dst>'"`（オンラインバックアップAPI）で行うため、旧バージョンのオーケストレータを稼働させたまま実行しても不整合なコピーにならない（`scripts/backup_usage_db.sh`と同じ手法）
- **上書き挙動**: 新展開先に同名ファイルが既に存在する場合、既定ではスキップ（何度実行しても安全）。`--force`指定時は`<file>.bak-<timestamp>`へリネームしてバックアップした上で上書きする
- **inbox用ラベルの作成（issue #288）**: ファイル移行の後に、新展開先の`config/projects.yaml`（`--force`無しでコピーがスキップされた場合も移行先の既存ファイルが対象）に載っている全リポジトリへ、`inbox` / `bug` / `enhancement` / `other`のうち不足しているラベルだけを`gh label create`で作成する（冪等）。`gh`未導入・未認証・権限不足・リポジトリ到達不可の場合は、ファイル移行の成否とは切り離して警告を出して続行し、失敗したリポジトリと手動実行手順を最後にまとめて表示する。`--skip-labels`で省略できる。新規プロジェクトは`add_project.sh`が同じラベルを作成する。ラベルの名前・色・説明は`labels.py`の`INBOX_LABEL_DEFS`・`add_project.sh`・`migrate.sh`で同じ値を持つ（変更時は3箇所を揃える）。
- **旧ディレクトリの扱い**: 移行ツールは旧ディレクトリを読み取り専用で扱い、削除・アーカイブは行わない。新バージョンの動作確認（`bin/start.sh`起動後、ダッシュボードでプロジェクト一覧・利用量履歴が表示されること）が済むまで旧バージョンを併用できるようにするため、削除するかどうかは利用者の判断に委ねる（SETUP.md「10. アップグレード手順」参照）

## 成果物

- 本書（データモデル定義、状態遷移フロー、API仕様、Agent Runner連携仕様、通知フロー、権限設計、配布パッケージ化設計）
- [design-prompt-dashboard.md](./design-prompt-dashboard.md)（Claudeのチャットでの画面設計用プロンプト。デザイン本体はArtifacts）

## 参考

- [要件定義書](./requirements.md)
- [アーキテクチャ設計書](./architecture.md)
- [poc-results.md](https://github.com/nosetech/research-log/blob/main/log/2026/07/autonomous-dev-orchestration/poc-results.md)
