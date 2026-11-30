---
name: fix-github-issue
description: github issueを対応する
disable-model-invocation: false
---

GitHub issueを分析して対応してください: issue番号 $ARGUMENTS

以下の手順で進めてください。

1. **Issue 詳細の取得**
   - `gh issue view <issue-number>` で issue 詳細を取得

2. **問題の理解**
   - Issue の説明、背景、要件を理解する

3. **関連ファイルの検索**
   - 実装に必要なファイルを特定する
   - docs/にあるドキュメントも修正すべき箇所があるか特定する

3.5. **ダッシュボード（dashboard/以下）の画面に関わるissueの場合**

- CLAUDE.md「画面デザインの実装ルール」に記載のArtifacts URLについて、まず `Artifact` ツール（`action: "list"`、`scope: "files"` でファイル一覧 → `action: "read"` で `project/ProducerDesk.dc.html` と `project/ProducerDesk.logic.js`）でデザインの実ソースを直接取得し、対象コンポーネントのスタイルオブジェクト定義（色・余白・border-radius・アニメーション等）をそのまま読み取る（`WebFetch`は認証エラーで使えない）。取得結果が途中で欠けていないか確認する
- `Artifact` ツールが使えない場合（未ログイン・ツール無効等）はフォールバックしない。プレビュー画面のクリック操作でのコード選択やズームしての目視推測は不正確になりうるため代替にせず、その旨を明記してその場で作業を停止し人間に確認を求める
- テキストの設計文書（docs/design-prompt-dashboard.md等）にはレイアウトの要件のみが書かれており、色やアイコンの指定はデザインそのものにしかないことに注意する
- **対象画面のデザインがまだ存在しない場合**（ファイル一覧で該当コンポーネントが見つからない等）、自分でレイアウトや配色を創作しない。`Artifact` ツールで既存デザインを直接編集して作り直すことはせず、人間にClaudeのチャットでのデザイン作成を依頼する（デザイン修正はClaudeのチャットから指示して行う）
  - docs/design-prompt-dashboard.md / -diff.md と同じ形式で、チャットに貼る要件をまとめて人間に提示する
  - 既存のマスターファイル `project/ProducerDesk.dc.html` を直接上書きせず、作業ブランチ名を使った新規ファイル（例: `project/feature/issue-XX-xxx.dc.html`）としてデザインを作成するよう、チャット指示に明記する
  - キャンバス上の要素クリックによるコード選択、プレビューのズームスクリーンショットからの目視推測は行わない（CLAUDE.md「画面デザインの実装ルール」参照、値の取得は必ず `Artifact` ツール経由で行う）
  - 人間によるデザイン作成が完了したら（`Artifact` の `list` で新規ファイルの存在を確認）、そのファイルを `read` で取得して実装を進めてよい。コードとデザインは併せてPRレビュー時に確認される
  - マスターファイル（`project/ProducerDesk.dc.html`）へのマージは人間がArtifacts上でレビュー・承認した後に行う操作であり、本スキルの範囲では実施しない
- 実装後は `mcp__claude-in-chrome__*` で完成品と（マスターではなく）作業ブランチ名のデザインファイルのプレビューを並べて見た目が一致することを確認する

  3.6. **ローカルLLMの補助的活用**

- コード変更そのものを伴わない補助的な作業（コードレビュー支援・デバッグ調査の下調べ・日本語ドキュメント生成）では、必要に応じてローカルLLM（Ollama）を併用してよい（PR #61 / docs/basic-design.md 4章「モデルルーター設定設計」と同じ方針。Agent Runner本体への実装は `orchestrator/orchestrator/agent_runner.py` の `AGENT_RUNNER_LOCAL_LLM_INSTRUCTION` 参照）。モデルの利用可否確認はMCP `ollama-client`でよいが、実際の生成呼び出しは環境変数`$OLLAMA_BENCH_PATH`が指す`ollama-bench`コマンド（オーケストレータが解決済みの絶対パスを子プロセスの環境変数として渡す。`--record --repo <repo> --issue-number <issue番号>`付き）経由でOllama REST APIを直接呼び出す。MCP `mcp__ollama-client__ollama_chat`はトークン数・処理時間メトリクスを返さず`config/usage.db`に利用量を記録できないため使わない（issue #107）
- タスク種別ごとの推奨モデル:
  - コードレビュー支援: `deepseek-coder-v2:16b`
  - デバッグ調査の下調べ: `deepseek-coder-v2:16b`
  - 日本語ドキュメント生成: `gemma2`
  - 上記以外・速度優先の簡易チェック: `qwen2.5-coder:7b`
- 呼び出すかどうか・どのモデルを使うかは状況に応じて自身で判断してよい。ただし、コード変更そのもの（ステップ5の実装）にはローカルLLMの出力をそのまま採用せず、必ず自分自身（Claude Code）が最終的な変更を行う（ローカルLLMはFunction Callingの信頼性に課題があるため）

4. **実装の計画**
   - 実装に必要な手順を分析する
   - 関連するコンポーネント、変更ファイル、テスト方針を確認する
   - プランモードを使わず、スキル内で直接分析を進める
   - 計画内容をまとめてコンソール出力してから次へ進む

5. **コードの実装**
   - feature/\* ブランチで実装を進める
   - ダッシュボードの画面に関わる場合は、実装後に同じブラウザ操作ツールで実装結果とArtifactsのデザイン（新規作成した場合は作業ブランチ名のファイル）を見比べ、配色・アイコン等の細部が一致することを確認する（3.5参照）

6. **プルリクエスト作成**
   - develop ブランチへのプルリクエストを作成する
   - PR の説明に「Closes #issue-number」を記載する
   - ステップ3.5で作業ブランチ名の新規デザインファイルを使った場合は、マスターファイル（`project/ProducerDesk.dc.html`）へのマージが未承認・未実施である旨をPR説明に明記する
   - **PR 作成完了をコンソールに表示する**

7. **CI 完了待機と確認**

- GitHub Actions による CI が実行される
- CI 完了を待つ（`gh pr view <PR-number> --json statusCheckRollup` で確認）。**CI実行中であること自体は人間の判断が必要な状況ではない。**
- **チェック0件はCI無しを意味しない**（issue #350）。PR作成・push直後はCIが未開始で`gh pr checks`が`no checks reported`を返したり`statusCheckRollup`が空になったりする。CIの有無は`.github/workflows/`のワークフロー定義（対象ブランチ・`paths`等の条件にPRが該当するか）で判断し、該当するワークフローがあればCI待ちとして扱う。作業結果セクションの`CI: 未設定`は、該当するワークフローが存在しないことを確認できた場合に限る
- **まず、このセッションがオーケストレータから起動されたAgent Runnerかを判定する。** 以下の機械可読マーカーは、Agent Runnerの最終応答がissueコメントとして投稿され、オーケストレータ（`ci_watcher`）が`status:in-progress`のissueの最新コメントから読み取る経路でのみ意味を持つ。ユーザーと直接対話しているセッション（`/fix-github-issue`をCLIから手動実行した場合等）で返信に書いても、どこにも投稿されず何も起きないノイズになるため**付けない**。
  - Agent Runnerである: システムプロンプトに「producer-deskオーケストレータからディスパッチされたAgent Runnerとして」という趣旨の指示があり、かつ`echo "$OLLAMA_BENCH_PATH"`が空でない（Agent Runnerは子プロセスの環境変数として必ず設定する）。
  - 判断に迷う・どちらか一方しか満たさない場合は、Agent Runnerではない（対話セッション）として扱う。
  - 対話セッションでは、マーカーを付けずにCIの状況（`gh pr view <PR番号> --json statusCheckRollup`の結果）をユーザーに伝え、CI完了後にユーザーから連絡をもらって次のステップへ進む（短時間で終わりそうなら、数十秒おきの単発確認を数回行うのは構わないが、長時間の`sleep`チェーンは使わない）。
- **（Agent Runnerの場合）`PENDING`/`IN_PROGRESS`の間、Bashツールでの`sleep`ポーリングやMonitorツールでの監視は使わないこと**（issue #173）。`sleep`を挟んだ長時間ポーリングはBashツールの長時間sleepチェーン検知でブロックされ実行できず、代替のMonitorツールにも20分のハードタイムアウトがあるため、CIがそれより長くかかると実際の完了を待たずに強制終了させられる。これを受けてAgent Runnerがただターンを終了すると、正常終了時の決定的フォールバック（issue #78由来）がCI待ちでの意図的な終了とラベル遷移漏れを区別できず、`needs-human-decision`へ誤って強制遷移してしまう（issue #86で実際に再発）。
- （Agent Runnerの場合）代わりに、`status:in-progress`のままこのターンを終了し、最終応答に以下の機械可読マーカーを埋め込む（本文とマーカーの間は空行で区切る）。CI完了の検知と後続処理（レビュー実施・レビュー結果のPRコメント投稿・ラベル遷移判断）の自動再開はオーケストレータのポーリングが担うため、自分自身でCI結果が出るまで待ち続ける必要はない。
  ```
  <!-- producer-desk:ci-wait
  {"pr_number": <PR番号>}
  -->
  ```
- オーケストレータからCI完了検知に伴い再開された場合は、`statusCheckRollup`の結果を確認し、SUCCESSであれば次のステップへ進む。エラーがあれば、原因を調査して修正する

8. **コードレビュー実施**
   - サブエージェント `code-reviewer` を使用して、実装コードの詳細レビューを実施する
   - 重大な問題、改善提案を含むレビュー結果を取得する

9. **レビュー結果をプルリクエストに投稿**
   - 取得したレビュー結果を、以下のコマンドでプルリクエストに投稿する：

   ```bash
   gh pr comment <PR-number> --body "レビュー結果のテキスト"
   ```

   - **コメント投稿完了まで、このステップは完了とはみなさない**
   - コメント投稿後、PR の URL をコンソールに表示する
