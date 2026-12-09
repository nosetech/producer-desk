# producer-desk セットアップ手順

このtarballには、producer-deskをビルド済みの状態で動かすために必要なファイル一式が含まれています。開発者向けの詳細（ソースコード・テスト・設計ドキュメント等）は含まれていません。開発に参加する場合は [GitHubリポジトリ](https://github.com/nosetech/producer-desk) を参照してください。

## 前提

以下はOS側の前提としてあらかじめインストールしておく必要があります（このtarballには含まれません）。

- Node.js 20以降（`node -v`で確認。`PATH`上に古いNodeが先にあると、起動スクリプトがエラーで停止する）
- Python 3.11以降
- [GitHub CLI (`gh`)](https://cli.github.com/)（`gh auth login` 済みであること。Agent Runnerが `gh issue comment --attach` で画像・動画を添付できるよう、またダッシュボードの返信欄・新規タスク作成から画像・動画を添付して送れるよう（issue #301）、v2.99.0 以上を推奨。満たさない場合はorchestrator起動時に警告ログが出る）
- [Claude Code CLI](https://claude.com/product/claude-code)（自走タスク本体の既定の実行手段。Pro/Maxプラン等のサブスクリプション認証済みであること）
- macOS（DBバックアップのlaunchd連携を含め、動作確認はmacOSのみ）

自走タスク本体の実行手段は上記のClaude Code CLI直利用（サブスクリプション内、追加コストなし）に固定されているわけではなく、プロジェクトごとに任意で[LiteLLM Proxy](https://docs.litellm.ai/)経由に切り替え、他プロバイダ（OpenAI等）やローカルLLM（Ollama等）を従量課金で利用することもできる。使わない場合は手順4の追加設定は不要（詳細は手順4参照）。

## 1. 展開

任意のディレクトリにtarballを展開する。

```bash
tar xzf producer-desk-<version>.tar.gz
cd producer-desk-<version>
```

## 2. 対象プロジェクトの設定

`config/projects.yaml.example` をコピーして `config/projects.yaml` を作成し、対象リポジトリとworktreeパスを記載する。

```bash
cp config/projects.yaml.example config/projects.yaml
```

`config/projects.yaml`のトップレベルには、ポーリング間隔等のタイミング系設定（いずれも省略可、省略時は既定値）を記載できる。値は正の数値のみ（0以下・数値以外は起動時エラー）で、変更の反映にはorchestratorの再起動（ダッシュボード向けの3項目はダッシュボードのリロード）が必要。詳細は`config/projects.yaml.example`のコメントを参照。

| キー | 既定値 | 内容 |
|------|--------|------|
| `polling_interval_seconds` | 300 | orchestratorがGitHubをポーリングする間隔（秒） |
| `ci_wait_timeout_hours` | 6 | CI完了待機のタイムアウト（時間）。超過すると`needs-human-decision`へ遷移する |
| `litellm_health_timeout_seconds` | 3 | LiteLLM Proxyのヘルスチェックのタイムアウト（秒） |
| `ollama_bench_timeout_seconds` | 300 | ollama-bench（ローカルLLM生成呼び出し）のタイムアウト（秒） |
| `issue_cache_ttl_seconds` | 60 | プロジェクト別issue一覧のクライアントキャッシュTTL（秒） |
| `dashboard_poll_interval_seconds` | 30 | ダッシュボードのポーリング間隔（秒） |
| `sync_tick_interval_seconds` | 30 | 「N分前」表示の更新間隔（秒） |

Privateリポジトリを管理対象にする場合は、`config/projects.yaml`のトップレベルに `github_token: ghp_...` を記載する（repo権限を持つトークン）。orchestratorが起動時に環境変数 `GH_TOKEN` へ反映し、`gh` コマンド・Agent Runner・コメント添付画像／動画のダッシュボード表示に使われる。平文で保存されるため `chmod 600 config/projects.yaml` で権限を絞ること。

UI変更のレビュー用にAgent Runnerが動画（Playwrightの `recordVideo`、`.webm`）を録画する場合は、実行ホストにPlaywright専用のffmpegを1回インストールしておく（約1.4MB。旧版のffmpegだとエラーなしで空ファイルになる）。

```bash
npx playwright-core install ffmpeg
```

対象リポジトリへの状態ラベル作成・worktreeの用意・このファイルへの追記は、`scripts/add_project.sh`で1コマンドにまとめて行える（`gh auth login`済みであること）。

```bash
./scripts/add_project.sh nosetech/project-a /Users/producer/worktrees/project-a
```

ベースブランチは省略時`develop`で、対象リポジトリに無ければ`main`→`master`の順にフォールバックする（3番目の引数で明示指定も可）。既にラベル・worktree・エントリが存在する場合はそれぞれスキップされ、何度実行しても安全。実行後はこのSETUPの手順5に従ってproducer-deskを（再）起動すること。

## 3. Slack通知設定（任意）

判断待ち・レビュー待ち発生時のSlack通知を使う場合は、`SLACK_WEBHOOK_URL` にIncoming WebhookのURLを設定してから `bin/start.sh` を実行する。未設定の場合、通知処理は単にスキップされる（起動エラーにはならない）。以下いずれかの方法で設定する。

**方法A: `.env` ファイルに記載する（推奨）**

`.env.example` をコピーして `.env` を作成し、`SLACK_WEBHOOK_URL` の行のコメントを外してURLを記載する。`bin/start.sh` が起動のたびに自動で読み込むため、以後は環境変数を都度exportする必要がない。`ORCHESTRATOR_PORT`・`DASHBOARD_PORT`・`LAN_IP`・`TAILSCALE_IP`（後述）も同様にここで設定できる。

```bash
cp .env.example .env
# .env を編集し、SLACK_WEBHOOK_URL=https://hooks.slack.com/services/xxx/yyy/zzz の
# 行のコメント（先頭の#）を外す
```

**方法B: シェルの環境変数として都度exportする**

```bash
export SLACK_WEBHOOK_URL=https://hooks.slack.com/services/xxx/yyy/zzz
./bin/start.sh
```

`.env` に記載した値とシェルでexportした値の両方が存在する場合、`.env` 側の値で上書きされる（`bin/start.sh`は起動のたびに`.env`を`source`するため）。恒常的な設定は方法A、その場限りの一時的な上書きには方法Bを使う、という使い分けを推奨する。

## 4. LiteLLM Proxyのセットアップ（任意）

自走タスク本体をプロジェクトごとにClaude Code CLI直利用以外の実行手段に切り替えたい場合（他プロバイダのAPI・ローカルLLMを従量課金で使いたい場合）は、LiteLLM Proxyを導入する。使わない場合、以下の設定は不要。

`config/litellm_config.yaml.example` をコピーして `config/litellm_config.yaml` を作成し、`model_list`にプロジェクトごとの実行手段として使いたいモデルを定義する。

```bash
cp config/litellm_config.yaml.example config/litellm_config.yaml
```

```yaml
model_list:
  # 例1: OpenAIのモデルをproject-aの実行手段として使う場合
  - model_name: project-a-openai-gpt4o
    litellm_params:
      model: openai/gpt-4o
      api_key: os.environ/OPENAI_API_KEY
    model_info:
      repo: nosetech/project-a

  # 例2: ローカルLLM（Ollama）をproject-bの実行手段として使う場合
  - model_name: project-b-ollama-qwen
    litellm_params:
      model: ollama/qwen2.5-coder:7b
      api_base: http://127.0.0.1:11434
      num_ctx: 32768
    model_info:
      repo: nosetech/project-b
      max_session_tokens: 24000
      max_session_turns: 20
```

`litellm_params.model`にはプロバイダAPI側のモデル指定を、プロバイダAPIキーが必要な場合は`api_key`に`os.environ/<環境変数名>`の形式で参照する環境変数名を指定する（APIキー自体をこのファイルに直接書かないこと）。ローカルLLMの場合は`api_base`に接続先URLを指定する。`model_info.repo`には、この`model_name`を実行手段として使うプロジェクトのリポジトリ名を記載する（LiteLLM ProxyはPostgreSQL等のDBを使わない運用のため、プロジェクトごとの仮想キー発行は行わず、モデルエイリアス単位で利用量の帰属先リポジトリを区別する仕組みになっている）。

ローカルLLM（Ollama等）を使う場合、以下の2種類の追加設定を検討する（いずれも省略可、上のyaml例では設定済み）。

- **`litellm_params.num_ctx`（モデルのコンテキストウィンドウサイズ、必須推奨）**: 未指定の場合Ollama自体の既定値2048トークンが使われるが、Claude Code CLIの自動コンテキスト圧縮（compaction）時のプロンプトは会話履歴全体を含むためこれを容易に超過し、「the prompt is longer than the context length currently available to the model」という400エラーでセッションが異常終了する。値はOllamaホストのVRAM/RAM容量に収まる範囲で実機検証して決めること（大きすぎるとOOMの恐れがある）。
- **`model_info.max_session_tokens` / `max_session_turns`（会話量・ターン数の上限、いずれも省略時は無制限）**: Claude Code CLI自身の自動コンテキスト圧縮は`--autocompact`が100k〜1Mトークン範囲でしか設定できず、`num_ctx`程度の小さなモデル容量には間に合わない。そのためオーケストレータ側でこれらの上限を検知し、超過した回の完了処理（コメント投稿・ラベル遷移）を通常通り行った上で、セッションをリセットする旨のコメントを追加投稿する（次回のディスパッチから自然に新規セッションとして開始される）。`max_session_tokens`は`num_ctx`の7〜8割程度、`max_session_turns`は「`max_session_tokens` ÷ 1ターンあたりに消費するトークン数（実機の利用量記録等から見積もったもの）」より小さい値を目安にする。

設定後、以下で起動・停止する。

```bash
./bin/litellm_proxy_start.sh
./bin/litellm_proxy_stop.sh
```

初回起動時、LiteLLM Proxy専用の`litellm_proxy/.venv`を自動作成し`litellm[proxy]`をインストールする（オーケストレータ本体のvenvとは分離されている）。bindポートは環境変数`LITELLM_PROXY_PORT`（既定4000）、オーケストレータ・Agent Runnerが接続する先は`LITELLM_PROXY_URL`（既定`http://127.0.0.1:<LITELLM_PROXY_PORT>`）で上書きできる（他のポート系環境変数と同様、`.env`に記載しておくと起動のたびに自動で読み込まれる）。

起動後、ダッシュボードの手順6「使い方」で説明する設定ダイアログから、プロジェクトごとに実行手段をLiteLLM Proxy経由へ切り替える。issueコメントで都度切り替えることもできる（同じく手順6参照）。

**注意**: LiteLLM Proxy経由を選んだ場合、指定したモデルがClaudeモデルであっても、Claude Code CLI直利用時のサブスクリプション枠内（追加コストなし）ではなく、プロバイダAPIの従量課金に切り替わる。

### LiteLLM Proxyの常時起動（macOS launchd、任意）

`./bin/litellm_proxy_start.sh`は手動起動・PIDファイル管理のみのため、macOSの再起動やログアウト、プロセスクラッシュ時に自動復旧しない。ログイン時の自動起動・クラッシュ時の自動再起動をさせたい場合は、`scripts/com.nosetech.producer-desk.litellm-proxy.plist.example`を使ってlaunchdのLaunchAgentとして常駐化する。

```bash
cp scripts/com.nosetech.producer-desk.litellm-proxy.plist.example \
  ~/Library/LaunchAgents/com.nosetech.producer-desk.litellm-proxy.plist
```

コピー後のファイル内の `/path/to/producer-desk` を、展開先の実際の絶対パスに書き換える（`ProgramArguments`・`WorkingDirectory`・`StandardOutPath`・`StandardErrorPath`の4箇所）。`litellm_proxy/.venv`が未作成の場合は、launchd起動時のネットワークアクセスを避けるため、先に`./bin/litellm_proxy_start.sh`を一度手動実行して作成しておくこと（既に起動中の場合は`./bin/litellm_proxy_stop.sh`で停止してから進める）。

```bash
launchctl load -w ~/Library/LaunchAgents/com.nosetech.producer-desk.litellm-proxy.plist
```

読み込み後は自動的に起動し、プロセスが落ちた場合も`KeepAlive`により自動再起動される。停止する場合:

```bash
launchctl unload ~/Library/LaunchAgents/com.nosetech.producer-desk.litellm-proxy.plist
```

**注意**: `./bin/litellm_proxy_start.sh` / `stop.sh`（PIDファイル方式）とlaunchd管理は併用できない（ポートの二重bind・PIDファイルの不整合が起きる）。launchd化した後は、起動・停止を`launchctl load -w` / `unload`に一本化すること。

## 5. 起動・停止

```bash
./bin/start.sh
```

初回起動時、`orchestrator/.venv` を自動作成し、同梱の `orchestrator/dist/*.whl` をインストールしてから起動する（ネットワークアクセス不要、`pip install`のみ）。dashboardは`npm install`・ビルド不要のビルド済みNext.js standalone出力をそのまま起動する。

- orchestrator: `http://127.0.0.1:8787`（環境変数 `ORCHESTRATOR_PORT` で上書き可。dashboardの接続先もこのポートに自動追従する）
- dashboard: `http://127.0.0.1:3000`（環境変数 `DASHBOARD_PORT` で上書き可）

同一LAN内の別端末（スマートフォン等）からdashboardにアクセスする場合は、自機のLAN IPを環境変数 `LAN_IP` に設定してから起動する。

```bash
LAN_IP=192.168.1.xx ./bin/start.sh
```

外出先からTailscale経由でアクセスする場合は、自機・端末の双方にTailscaleをインストールして同一tailnetに参加させた上で、自機のTailscale IP（`tailscale ip -4`）を環境変数 `TAILSCALE_IP` に設定して起動する（`LAN_IP`とは同時に指定できない）。

```bash
TAILSCALE_IP=$(tailscale ip -4) ./bin/start.sh
```

起動後、Tailscaleに接続した端末のブラウザで `http://<TAILSCALE_IP>:3000` を開いてダッシュボードが表示されることを確認する（外出先・モバイル回線の端末でも同様）。

アプリケーションレベルの追加認証（Basic認証等）は設けていないため、信頼できるLAN内、またはtailnet内でのみ利用すること。

停止する場合:

```bash
./bin/stop.sh
```

orchestratorとdashboardを個別に起動・停止したい場合（issue #326）は`./bin/backend_start.sh` / `./bin/backend_stop.sh`（orchestrator）、`./bin/frontend_start.sh` / `./bin/frontend_stop.sh`（dashboard）を使う。PIDファイル・ログ・`.env`の扱いは`start.sh` / `stop.sh`と同一で、一括と個別を混在させても停止できる。launchd登録中は`start.sh`と同様に併用できず、案内を出して失敗する。

### 本体の常時起動（macOS launchd、任意）

`./bin/start.sh`はPIDファイル方式の手動起動のため、macOSの再起動・ログアウト・プロセスクラッシュ時に自動復旧しない。自動復旧させたい場合は、同梱の`./bin/service.sh`でorchestrator・dashboardをlaunchdのper-user LaunchAgentとして登録する。**ログイン中のみ動作する**（ログイン前の起動が必要なLaunchDaemonは対象外）。

```bash
./bin/service.sh install     # plist生成・登録・起動（再実行で設定変更を反映）
./bin/service.sh status      # 登録・稼働状況
./bin/service.sh restart     # 再起動（.env / config/projects.yaml の変更反映に使う）
./bin/service.sh stop        # 停止（次回ログインまたは start まで停止）
./bin/service.sh start       # 停止中のサービスを起動
./bin/service.sh uninstall   # 停止・登録解除・plist削除
```

- `install`は、`config/projects.yaml`が無い場合（クラッシュループになるため）、`gh`・`claude`・`node`が見つからない場合、`LAN_IP`と`TAILSCALE_IP`を同時指定した場合に失敗する。`orchestrator/.venv`が無ければ`start.sh`と同様に作成する
- launchd下の`PATH`には、`install`実行時に`gh`・`claude`・`node`のあるディレクトリが自動で設定される（別のPATHを使いたい場合は環境変数`SERVICE_PATH`で明示する）。`.env`は`start.sh`と同じ処理で起動時に読み込まれるため、`SLACK_WEBHOOK_URL`等の転記は不要。`ORCHESTRATOR_PORT`・`DASHBOARD_PORT`・`LAN_IP`・`TAILSCALE_IP`の扱いも`start.sh`と同じ（dashboardの`ORCHESTRATOR_URL`は実行時の環境変数のため、ポートを変えても再ビルドは不要）
- クラッシュ時は自動再起動される（再起動間隔は30秒以上に制限される）
- ログは`start.sh`と同様に`logs/orchestrator.log`・`logs/dashboard.log`が日次ローテーションされる。起動前のエラー（`.env`や`projects.yaml`の不備等）は`logs/<orchestrator|dashboard>.launchd.stderr.log`に出る
- **`./bin/start.sh` / `./bin/stop.sh`とは併用できない**。launchd登録中に`start.sh`を実行した場合、`start.sh`手動起動中に`service.sh install`/`start`/`restart`を実行した場合は、案内メッセージを出して失敗する。手動運用に戻す場合は`./bin/service.sh uninstall`を実行する
- Macがスリープしている間は、LAN・Tailscale経由でdashboardに到達できない。常時利用する場合は、システム設定の省エネ設定でスリープを抑止する（または`caffeinate`を使う）こと（本スクリプトの対象外）
- `bin/dev_instance.sh`による確認用インスタンス（git clone環境専用、18000番台ポート）とは独立しており、干渉しない

手動でlaunchdに登録する場合の参考として、`install`が生成するplistの元になる例を`scripts/com.nosetech.producer-desk.orchestrator.plist.example`・`scripts/com.nosetech.producer-desk.dashboard.plist.example`に残している（通常は`service.sh`を使うこと）。

## 6. 使い方

起動後、ブラウザで`http://127.0.0.1:3000`（またはLAN IP経由）を開くとダッシュボードが表示される。

- **判断待ち一覧**: `needs-human-decision`ラベルが付いたissue（Agent Runnerが自ら「人間の判断が必要」と判断して停止したもの）が横断的に並ぶ。各カードには、AIの最終応答に「判断が必要な事項」セクションがあればその判断事項が番号付きで表示される（無ければ最新コメントの要約）。「返信」から自由記述で指示（判断の回答・方針変更・追加情報の提供等をそのままコメント投稿する）すると、Agent Runnerが再開する。専用の「却下」操作はなく、方針を変えたい場合も自由記述で伝える。
- **レビュー待ち一覧**: `status:in-review`ラベルが付いたissue（Agent RunnerがPRを作成し終えたもの）が並ぶ。紐づくPRへのリンクが表示されるので内容を確認し、「承認」でそのPRをsquash mergeしてissueをクローズする。差し戻したい場合は自由記述で修正指示を送ると、Agent Runnerが同じPRブランチで対応を続ける。
- **新規タスクの作成**: プロジェクトを選び、タイトルと自由記述のプロンプト（指示内容）を入力してissueを新規作成できる。「即時着手」を選ぶとすぐにAgent Runnerがディスパッチされ、「todo登録」を選ぶと`status:todo`のまま登録だけ行われ、後で着手を指示できる。
- **プロジェクトの並行状況**: プロジェクト（リポジトリ）ごとに、直近更新issueの状態と状態別のissue件数が表示される。ラベルは付いているのに対応するAgent Runnerのプロセスが実際には動いていない異常（`status:in-progress`のまま停止している等）は警告アイコンで示される。
- **プロジェクトの実行設定**: 各プロジェクトチップの歯車アイコンから設定ダイアログを開き、そのプロジェクトの自走タスク本体の実行手段（既定の「Claude Code」、または手順4の「LiteLLM Proxy経由」）を選択・保存できる。「LiteLLM Proxy経由」を選ぶ場合は、`config/litellm_config.yaml`の`model_list`で定義したモデルエイリアスを併せて選ぶ（未定義の場合はその旨が表示され、先に設定ファイルを編集する必要がある）。ここでの設定はプロジェクトの既定値で、後述のissueコメントによる都度上書きが優先される。
- **Slack通知**: 判断待ち・レビュー待ちが新規に発生すると、設定したSlackチャンネルに通知が届く（起動時点で既に判断待ち・レビュー待ちだったissueは再通知しない）。

GitHub issueに直接コメントを書いても（ダッシュボードを介さなくても）、次回ポーリング（最大5分後）でAgent Runnerへの指示として検知される。

個別issueに限定してその場限りで実行手段を切り替えたい場合は、issueコメント本文の独立した行に`/model claude_code`（Claude Code CLI直利用に戻す）または`/model litellm:<モデルエイリアス>`（`config/litellm_config.yaml`の`model_name`を指定、例: `/model litellm:project-a-openai-gpt4o`）と書く。この指定はそのissueに保存され、プロジェクトの既定設定より優先して以降のディスパッチ（`--resume`による再開時も含む）に使われ続ける。ディレクティブ行だけを送った場合（作業指示を伴わない場合）は、実行手段の切り替えのみとして扱われ、Agent Runnerは直前までの作業を継続する。

ダッシュボードの指示入力欄（「判断待ち一覧」からの返信、「新規タスク作成」の両方）には「使用するモデル」セレクタがあり、構文を手打ちしなくても切り替えられる。「プロジェクトの既定のまま」／「Claude Code」／LiteLLM Proxy経由の各モデルエイリアス（対象プロジェクト向けに定義済みのもの）から選ぶと、テキストエリアの先頭に`/model …`行（と空行）が自動で挿入される。選び直すと直前に挿入した行が置き換わり、「既定のまま」に戻すと行が取り除かれる。挿入後もテキストエリアは編集でき、最終的に送信されるのはテキストエリアの内容そのものである。

## 7. ログ

各種ログはすべて展開先ルート直下の`logs/`ディレクトリに出力される。

- **Agent Runnerの実行ログ**: `logs/<repo>/<timestamp>.log`（`<repo>`は対象リポジトリ名、`<timestamp>`は日本時間基準の実行開始時刻）に、issueへのディスパッチ1回ごとに1ファイルとして記録される。実行中も随時追記されるため、`tail -f logs/<repo>/<timestamp>.log`で進行状況をリアルタイムに確認できる。ダッシュボードの「プロジェクトの並行状況」で異常（実行中プロセスが見つからない等）が疑われる場合の一次切り分けにも使える。古いログファイルは、`config/projects.yaml`の`log_retention_days`（既定7日）より更新日時が古くなった時点で、次回の実行完了時に自動削除される。
- **dashboardのログ**: `logs/dashboard.log`にNext.jsサーバー自体の標準出力・標準エラー出力が記録される。`orchestrator.log`と同様に日次（JST 0時）でローテーションし、`log_retention_days`分保持される。
- **orchestratorのログ**: `logs/orchestrator.log`に`時刻(JST) [レベル] メッセージ`形式で記録される。日付単位でローテーションし、`log_retention_days`（既定7日）分保持される。万一この仕組み自体が動き出す前にクラッシュした場合の記録は、フォールバックとして`logs/orchestrator.stderr.log`に残る（同様に日次ローテーション）。

## 8. システムの動作仕様（概要）

producer-deskは独自のデータベースを持たず、**GitHub Issuesを正のデータストア**として動作する。詳細設計は[`docs/basic-design.md`](https://github.com/nosetech/producer-desk/blob/master/docs/basic-design.md)（GitHubリポジトリ側、このtarballには同梱されない）を参照。ここでは運用者が押さえておくべき挙動の要点のみをまとめる。

- **状態はラベルで管理される**: 各issueには常に1つだけ状態ラベルが付与される。`status:todo`（未着手）→ `status:in-progress`（作業中）→ `needs-human-decision`（判断待ち）または`status:in-review`（レビュー待ち）→ `status:closed`（完了）という流れで遷移し、いずれのラベル付け替えもAgent Runnerまたはオーケストレータ自身が自動で行う（人間が手動でラベルを付け替える必要は基本的にない）。
- **5分間隔のポーリング**: オーケストレータは5分ごとに対象リポジトリのissue一覧を取得し、ラベル遷移の検知・判断待ち/レビュー待ちの集約・Slack通知を行う。ダッシュボードから操作した直後は同期的に最新状態へ更新されるため、5分待たずに反映される。
- **Agent Runnerが自動で行うこと**: ディスパッチされると、Claude Code CLI（`claude -p --dangerously-skip-permissions`）が対象プロジェクトのworktree内でフル自動実行され、調査・実装・テスト・PR作成・ラベルの自己更新までを行う。1プロジェクトにつき同時に実行されるAgent Runnerは1つのみで、複数の指示が重なった場合はプロジェクトごとのキューで順次処理される。
- **Agent Runnerが自動で行わないこと**: 設計判断が必要と自ら判断した場合は`needs-human-decision`で停止し、人間の承認なしにPRをマージすることはない。issueの再オープンはproducer-deskの操作範囲外で、再着手させたい場合は人間がGitHub上でreopenする必要がある。issueのクローズ自体は、レビュー承認時にproducer-desk（オーケストレータ）がPRのsquash merge後に明示的に行う（GitHubのPRマージによる自動クローズには依存しない。本プロジェクトのPRは`develop`向けのため、GitHubの`Closes #`による自動クローズが働かないための対処）。
- **権限・ネットワーク**: 現時点では同一LAN内からのアクセスのみを想定し、アプリケーションレベルの追加認証（Basic認証等）は設けていない。外出先からのアクセス（Tailscale経由）は将来拡張として別issueで対応予定。Agent Runner自体は`--dangerously-skip-permissions`でworktree内のフル自動実行を許可されている。
- **Agent Runner実行時はユーザー個別のClaude Code設定が適用されない場合がある**: Agent Runnerは`claude -p`によるheadless（非対話）実行のため、対話セッションでは有効な利用者個人の`~/.claude/settings.json`のフック（特に`mcp_tool`タイプの`SessionStart`フック等）やグローバル`CLAUDE.md`の指示が、Agent Runner実行時には適用されない場合がある。確実に反映させたい指示（回答言語等）は、対象プロジェクトリポジトリ自身の`CLAUDE.md`に明記する（Agent Runnerは対象プロジェクトのworktreeをカレントディレクトリとして起動されるため、そのプロジェクトのCLAUDE.mdは確実に読み込まれる）。

## 9. DBバックアップ（macOS launchd、任意）

`config/usage.db`（利用量・コスト記録用SQLite）はローカルファイルで自動的にはバックアップされない。`scripts/backup_usage_db.sh` と launchd の per-user LaunchAgent を使って日次バックアップする場合は、以下の手順を行う。

```bash
cp scripts/com.nosetech.producer-desk.backup-usage-db.plist.example \
  ~/Library/LaunchAgents/com.nosetech.producer-desk.backup-usage-db.plist
```

コピー後のファイル内の `/path/to/producer-desk` を、展開先の実際の絶対パスに書き換える（`ProgramArguments`・`StandardOutPath`・`StandardErrorPath`の3箇所）。

```bash
launchctl load -w ~/Library/LaunchAgents/com.nosetech.producer-desk.backup-usage-db.plist
```

読み込み後は毎日3:00（システムのタイムゾーン設定に従う）に自動実行される。バックアップ先はデフォルト`~/Backups/producer-desk/`で、環境変数`BACKUP_DEST_DIR`で上書きできる（`launchd`から実行する場合はplistの`EnvironmentVariables`キーで設定する）。保持世代数はデフォルト30日分で、環境変数`BACKUP_RETENTION_DAYS`で上書きできる。

## 10. アップグレード手順

新バージョンのtarballへ移行する際、`scripts/migrate.sh`を使うと、旧バージョンの展開先ディレクトリに蓄積したユーザー固有の状態ファイル（`config/projects.yaml`・`config/usage.db`・`config/sessions.json`・`config/snippets.yaml`（定型文）・`config/prompts.yaml`（編集したプロンプト）・`config/execution_overrides.json`・`config/litellm_config.yaml`・`.env`・任意で`logs/`）を手動コピー無しで引き継げる。

AIによる計画作成で未承認のまま残っている計画（`config/plan_jobs.json`）は引き継がれないため、移行前に旧バージョンのダッシュボードで承認または破棄しておくこと。

```bash
# 1. 新バージョンのtarballを別ディレクトリに展開する（旧ディレクトリは残したまま）
tar xzf producer-desk-<new-version>.tar.gz
cd producer-desk-<new-version>

# 2. 旧バージョンの展開先ディレクトリを指定して移行する
./scripts/migrate.sh /path/to/producer-desk-<old-version>

# 3. 移行後、新バージョン側で起動する
./bin/start.sh
```

- 実行ログ（`logs/`）も引き継ぎたい場合は `--with-logs` を付ける（必須ではないファイルのため既定では対象外）
- 新バージョン側に同名ファイルが既に存在する場合、既定ではスキップされる（何度実行しても安全）。上書きしたい場合は `--force` を付ける。この場合、既存ファイルは`<file>.bak-<timestamp>`にバックアップされてから上書きされる
- `config/usage.db`はSQLiteのオンラインバックアップ機能でコピーされるため、旧バージョンのオーケストレータを稼働させたまま安全に実行できる。スキーマバージョンが移行ツール側の対応バージョンと一致しない場合（将来テーブル定義が変更された場合）は自動移行せずエラーで停止するので、その場合は都度案内に従うこと
- 移行後、新バージョンの`config/projects.yaml`に載っている全リポジトリへ、inbox機能（issue #288）が使うラベル（`inbox` / `bug` / `enhancement` / `other`）のうち不足分だけが`gh`で自動作成される（既存ラベルはスキップされ、何度実行しても安全）。`gh`が未導入・未認証、または権限不足の場合は警告のみで続行し、失敗したリポジトリと手動実行手順が最後に表示される。作成しない場合は `--skip-labels` を付ける
- 移行後、旧ディレクトリは自動では削除されない。新バージョンの動作確認（ダッシュボードでプロジェクト一覧・利用量履歴が表示されること等）が済むまでは残しておき、問題なければ利用者自身の判断で削除してよい

## トラブルシューティング

- **`config/projects.yaml が見つかりません`**: 手順2を実施していない。`config/projects.yaml.example` からコピーして作成する。
- **`orchestrator/dist/*.whl が見つかりません`**: 配布パッケージ（tarball）が壊れている可能性がある。ダウンロードし直す。
- **ポートが衝突する**: 環境変数 `ORCHESTRATOR_PORT` / `DASHBOARD_PORT` （LiteLLM Proxyを使っている場合は `LITELLM_PROXY_PORT` も）で別ポートを指定する。
- **`orchestrator/.venv/bin/orchestrator` コマンドを直接実行しても `config/projects.yaml` が見つからないと言われる**: このコマンドは実行時のカレントディレクトリを展開先ルート（このファイルがある場所）とみなして`config/`・`logs/`を探す。必ず展開先ルートで `./bin/start.sh` 経由で起動し、`orchestrator`コマンドを別ディレクトリから直接実行しないこと。
- **LiteLLM Proxy経由を選んでいるのに、実行結果がClaude Code CLI直利用にフォールバックされたと通知される**: LiteLLM Proxyプロセスが起動していない、または応答しない場合、Agent Runnerはその旨をissueコメントで通知した上で自動的にClaude Code CLI直利用にフォールバックする（自走タスクの進行自体を止めないための挙動で、`needs-human-decision`には遷移しない）。プロジェクト・issueに保存済みの実行手段の設定自体は変更されないため、`./bin/litellm_proxy_start.sh`でLiteLLM Proxyを起動し直せば、次回以降のディスパッチから再びLiteLLM Proxy経由が使われる。
