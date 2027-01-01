"""Agent Runner連携: Claude Code CLIのワンショット起動・監視・ログ収集。

仕様: docs/basic-design.md 3章（Agent Runner連携設計）
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from orchestrator.config import (
    DEFAULT_LOG_RETENTION_DAYS,
    EXECUTION_MODE_CLAUDE_CODE,
    EXECUTION_MODE_LITELLM_PROXY,
    REPO_ROOT,
    Project,
)
from orchestrator.execution_mode import (
    ExecutionSettings,
    GetExecutionOverrideFn,
    PersistExecutionOverrideFn,
    resolve_execution_settings,
)
from orchestrator.execution_override_store import (
    get_execution_override as store_get_execution_override,
)
from orchestrator.execution_override_store import (
    persist_execution_override as store_persist_execution_override,
)
from orchestrator.github_client import (
    BOT_COMMENT_MARKER,
    AppendPrIssueReferenceFn,
    FindOpenPrByBranchFn,
    GetCurrentBranchFn,
    PostCommentFn,
    ResolvePrNumberFn,
)
from orchestrator.github_client import append_pr_issue_reference as gh_append_pr_issue_reference
from orchestrator.github_client import find_open_pr_by_branch as gh_find_open_pr_by_branch
from orchestrator.github_client import get_current_branch as gh_get_current_branch
from orchestrator.github_client import post_comment as gh_post_comment
from orchestrator.github_client import resolve_pr_number as gh_resolve_pr_number
from orchestrator.labels import (
    STATUS_IN_PROGRESS,
    STATUS_IN_REVIEW,
    STATUS_NEEDS_HUMAN_DECISION,
    AddLabelFn,
    GetLabelsFn,
    RemoveLabelFn,
    gh_add_label,
    gh_get_labels,
    gh_remove_label,
    transition_label,
)
from orchestrator.limit_wait import build_limit_wait_marker, extract_limit_resume_attempt
from orchestrator.litellm_model_config import SessionGuardSettings
from orchestrator.litellm_model_config import (
    resolve_session_guard_settings as litellm_resolve_session_guard_settings,
)
from orchestrator.litellm_proxy import build_env_overrides as litellm_build_env_overrides
from orchestrator.litellm_proxy import is_healthy as litellm_is_healthy
from orchestrator.litellm_proxy import resolve_api_key as litellm_resolve_api_key
from orchestrator.litellm_proxy import resolve_base_url as litellm_resolve_base_url
from orchestrator.process_errors import format_process_error
from orchestrator.prompts import (
    USER_NAME_SPEC,
    PromptSpec,
    RequiredToken,
    load_overrides_safe,
    render_prompt,
    resolve_prompt_text,
)
from orchestrator.session_context_guard import (
    read_latest_context_tokens,
    resolve_transcript_path,
)
from orchestrator.session_store import SessionState
from orchestrator.session_store import clear_session_state as store_clear_session_state
from orchestrator.session_store import get_session_state as store_get_session_state
from orchestrator.session_store import persist_session_state as store_persist_session_state
from orchestrator.timezone import JST
from orchestrator.usage_store import (
    LocalLlmUsageReport,
    RecordLocalLlmUsageReportFn,
    RecordUsageFn,
    UsageRecord,
    parse_limit_reset_at,
    parse_limit_reset_text,
)
from orchestrator.usage_store import (
    record_local_llm_usage_report as store_record_local_llm_usage_report,
)
from orchestrator.usage_store import (
    record_usage as store_record_usage,
)

logger = logging.getLogger(__name__)

DEFAULT_LOGS_DIR = REPO_ROOT / "logs"

PopenFn = Callable[..., subprocess.Popen]
NowFn = Callable[[], datetime]
UuidFn = Callable[[], str]
GetSessionStateFn = Callable[[str, int], SessionState | None]
PersistSessionStateFn = Callable[[str, int, SessionState], None]
ClearSessionStateFn = Callable[[str, int], None]
ResolveSessionGuardSettingsFn = Callable[[str | None], SessionGuardSettings]


@dataclass
class AgentRunResult:
    repo: str
    issue_number: int
    exit_code: int
    log_path: Path
    session_id: str
    success: bool


# issue #173: issue #152/#153は「CI待ちをneeds-human-decisionと能動的に誤判断する」
# 経路のみを塞いだが、以下3点の構造的要因により同症状が別経路で再発した
# （issue #86実行ログでの実地確認）。
# 1. #153が指示した「sleepを挟んだポーリング」はBashツールの長時間sleepチェーン
#    検知でブロックされ、そもそも実行できない。
# 2. 案内される代替手段のMonitorツールにも20分のハードタイムアウトがあり、CIが
#    それより長くかかると実際の完了を待たずに強制終了させられる。
# 3. Monitorの強制終了を受けてAgent Runnerが（能動的にneeds-human-decisionを選ぶ
#    のではなく）ただターンを終了すると、`run_agent_runner`のissue #78由来の
#    強制フォールバック安全網（status:in-progressのまま正常終了＝ラベル遷移漏れと
#    みなす設計）が、CI待ちでの意図的な終了もラベル遷移漏れと区別できず無条件に
#    needs-human-decisionへ遷移させてしまう。
#
# そのため「sleepポーリングで待つ」指示そのものを撤回し、CI待ちのために意図的に
# ターンを終了する場合はCI_WAIT_MARKER_PREFIXの機械可読マーカーを最終応答に
# 埋め込むよう指示する方式に変更した。`run_agent_runner`はこのマーカーを検出した
# 場合に限り強制フォールバックをスキップしstatus:in-progressを維持し
# （`extract_ci_wait_marker`参照）、CI完了の検知・自動再開はオーケストレータの
# ポーリング（`orchestrator.ci_watcher`）が担う。
CI_WAIT_MARKER_PREFIX = "<!-- producer-desk:ci-wait"

_CI_WAIT_MARKER_PATTERN = re.compile(
    re.escape(CI_WAIT_MARKER_PREFIX) + r"\s*(\{.*?\})\s*-->", re.DOTALL
)


def extract_ci_wait_marker(text: str | None) -> int | None:
    """本文（最終応答テキスト、またはissueコメント本文）からCI完了待機マーカーの

    対象PR番号を抽出する（issue #173）。マーカーが存在しない・JSONとしてパース
    できない・`pr_number`が整数でない場合は`None`を返す（AI自己申告への依存という
    点でissue #78・#82・#84と同種のリスクがあるため、信頼できない入力は静かに
    無視し、呼び出し元の正常系処理自体は壊さない）。`orchestrator.ci_watcher`が
    後続ポーリングでissueコメント本文を対象に呼び出す際にも共用する。
    """
    if not text:
        return None

    match = _CI_WAIT_MARKER_PATTERN.search(text)
    if match is None:
        return None

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        logger.warning("CI完了待機マーカーをJSONとしてパースできませんでした。")
        return None

    if not isinstance(data, dict):
        return None

    pr_number = data.get("pr_number")
    return pr_number if isinstance(pr_number, int) else None


# 状態遷移のうち、正常終了時のstatus:in-review・needs-human-decisionへの遷移は
# Agent Runner自身が`gh`コマンドで自己付与する設計（docs/basic-design.md 1章）。
# しかし実際にはこの指示がプロンプトに含まれていないと実行されないことがあり
# （issue #33: PR作成後もstatus:in-progressのままになり判断待ちが宙に浮いた）、
# `--append-system-prompt`で毎回明示的に指示することで確実性を上げる。
#
# issue #104: 当初「プルリクエストを作成した場合」を条件にしていたため、PR作成
# 直後に即座にstatus:in-reviewへ遷移してしまい、fix-github-issueスキルの後続
# ステップ（CI完了待ち・code-reviewerサブエージェントによるレビュー・レビュー
# 結果のPRコメント投稿）が完了する前にダッシュボードのレビュー待ち一覧（判定は
# ラベルのみを見る）にカードが出てしまう不具合があった。ラベル遷移は「PR作成」
# ではなく「そのissueについて自分がこのセッション内で行う一連の作業が完了した
# 時点」に紐付ける。
AGENT_RUNNER_LABEL_INSTRUCTION = (
    "あなたはproducer-deskオーケストレータからディスパッチされたAgent Runnerとして、"
    "GitHub issue {repo}#{issue_number} に取り組んでいます。"
    "以下の状態ラベル遷移は、オーケストレータ側では自動的に行われないため、"
    "該当する状況になったらあなた自身がghコマンドで実行してください。\n"
    "- {user_name}の判断が必要だと自ら判断した場合: "
    f"`gh issue edit {{issue_number}} --repo {{repo}} "
    f"--add-label {STATUS_NEEDS_HUMAN_DECISION} --remove-label {STATUS_IN_PROGRESS}`\n"
    "- プルリクエストを作成した場合: "
    f"`gh issue edit {{issue_number}} --repo {{repo}} "
    f"--add-label {STATUS_IN_REVIEW} --remove-label {STATUS_IN_PROGRESS}`\n"
    "  ただし、PR作成はこのコマンドを実行してよいタイミングの下限に過ぎません。"
    "CI完了待ち・コードレビューの実施・レビュー結果のPRへのコメント投稿など、"
    "そのissueについてこのセッション内で自分が続けて行う後続作業がある場合は、"
    "それらを全て終えるまでこのラベル遷移を実行しないでください。PR作成直後に"
    "即座に実行すると、まだレビュー結果が投稿されていないのにダッシュボードの"
    "レビュー待ち一覧に表示されてしまいます（ラベルの有無だけで判定するため）。\n"
    "  なお、CI完了待ちのように単に時間経過を要するだけの状況は、それ自体が"
    "needs-human-decisionへ遷移すべき理由にはなりません。CIが実行中"
    "（PENDING/IN_PROGRESS）の間、sleepを挟んだポーリングでの待機は行わないで"
    "ください（Bashツールの長時間sleepチェーン検知や、代替手段であるMonitorツール"
    "の20分タイムアウトにより、実行環境上ブロックされるか実際のCI完了を待たずに"
    "強制終了させられてしまいます）。代わりに、status:in-progressのままこのターンを"
    "終了し、最終応答に以下の機械可読マーカーを埋め込んでください（本文とマーカーの"
    "間は空行で区切る）。CI完了の検知と後続処理の再開はオーケストレータのポーリングが"
    "自動的に行うため、あなた自身がCI結果が出るまで待ち続ける必要はありません。\n"
    f"  {CI_WAIT_MARKER_PREFIX}\n"
    '  {"pr_number": <PR番号（整数）>}\n'
    "  -->\n"
    "  既存のPRへ追加pushして作業を終える場合（status:in-reviewからの追加指示への対応など）も、"
    "最終的に必ず上記のstatus:in-reviewへの遷移を実行してください。\n"
    "状態ラベル（status:todo / status:in-progress / needs-human-decision / "
    "status:in-review）は常にいずれか1つのみが付与されている状態を保ってください。"
)

# issue #86: ローカルLLM活用状況の機械可読マーカー。Agent Runner共通の指示文としては
# 出力を指示しない（ローカルLLMの併用方針はプロジェクト側のCLAUDE.md等に記載する）が、
# プロジェクト側の指示でこのマーカーが出力された場合に備え、パース処理は残す。
# 記載方法はREADME.mdの「補助モデル（MCP）の使用量を記録する」参照。
LOCAL_LLM_USAGE_MARKER_PREFIX = "<!-- producer-desk:local-llm-usage"


# issue #43: Agent Runnerが調査結果報告等の目的で`gh issue comment`等を生で
# 叩いてissueにコメントを投稿すると、`github_client.post_comment`が自動付与
# する`BOT_COMMENT_MARKER`が付かない。comment_watcher.py（新規コメント検知）
# は`BOT_COMMENT_MARKER`が本文に無いコメントを人間からの新規指示とみなすため、
# マーカー無しの自己投稿を誤って新規指示と検知し、同一内容を無限に再ディス
# パッチしてしまう（ラベルもneeds-human-decision→status:in-progressに巻き戻る）。
# AGENT_RUNNER_LABEL_INSTRUCTIONと同様、`--append-system-prompt`で毎回明示的に
# マーカー付与を指示する。
#
# issue #84: `run_agent_runner`はセッション終了時、`claude -p`の最終応答
# （`result`）を無条件に「Agent Runner実行結果:」としてissueコメント投稿する
# （本モジュール後方の`post_comment(..., f"Agent Runner実行結果:\n{summary}")`）。
# この投稿経路の存在をAgent Runnerに伝えていなかったため、対応完了時にAI自身が
# 能動的にも完了報告コメントを投稿してしまい、ほぼ同内容のコメントが2つ連続で
# 投稿される重複が発生していた（issue #80・#70・#77で確認）。能動的投稿は
# 「最終応答を待たずに人間へ可視化する価値がある場合」に限定するよう指示する。
AGENT_RUNNER_COMMENT_MARKER_INSTRUCTION = (
    "issueに調査結果・進捗等を報告するため`gh issue comment`や`gh api "
    ".../comments`等でissueコメントを直接投稿する場合、本文の末尾に必ず次の"
    "マーカーを付与してください（本文とマーカーの間は空行で区切る）。\n"
    f"{BOT_COMMENT_MARKER}\n"
    "このマーカーが無いと、オーケストレータのコメント監視処理があなた自身の"
    "投稿を{user_name}からの新規指示と誤認し、同一内容を無限に再ディスパッチしてし"
    "まいます。\n"
    "なお、あなたのセッション終了時の最終応答（このメッセージへの最後の"
    "返信）は、オーケストレータが自動的に「Agent Runner実行結果:」という"
    "見出しを付けてissueコメントに投稿します。そのため、対応が完了した"
    "旨をあなた自身が重ねて完了報告コメントとして投稿する必要はありません"
    "（投稿すると同内容のコメントが2つ連続で並ぶ重複が発生します）。"
    "能動的なissueコメント投稿は、長時間かかる作業の途中経過など、最終応答を"
    "待たずに{user_name}へ可視化する価値がある場合に限定してください。"
)


# issue #82: Agent Runnerが日本語でPR本文を書く際、`issue #77で報告された...`の
# ように issue番号の直後に区切り文字を挟まず日本語が続く形だと、GitHub側の自動
# リンク解析がissue参照として認識せずcross-referenceイベントが生成されない
# （PR #81で発生。resolve_pr_numberはフォールバックを備えたが、そもそも正しい
# 記法で書けば発生しない問題のため、CLAUDE.mdの既存規約を`--append-system-prompt`
# でも重ねて明示する）。
AGENT_RUNNER_PR_INSTRUCTION = (
    "プルリクエストを作成する場合は、以下に従ってください。\n"
    "- 本文に対応するissue番号への参照を"
    "`Closes #<issue番号>`という形で、前後を空行で区切った独立した行として必ず"
    "含めてください。issue番号の直後に半角スペース・改行等の区切り文字を挟まず"
    "日本語（「で」「の」「を」等）を続けて書くと、GitHubの自動リンク解析が"
    "issue参照として認識せず、レビュー承認時にPRを自動解決できなくなります"
    "（issue #82）。「issue #77で報告された...」のような書き方は避けてください。"
)


# issue #164: `run_agent_runner`はセッション終了時、`claude -p`の最終応答を
# 無編集で「Agent Runner実行結果:」としてissueコメント投稿する（本モジュール
# 後方の`post_comment(..., f"Agent Runner実行結果:\n{summary}")`）。この投稿
# 経路の存在自体はissue #84対応のAGENT_RUNNER_COMMENT_MARKER_INSTRUCTIONで
# 既に伝えているが、「その最終応答がそのまま人間向け報告になる」ことを踏まえて
# 内容を書くようには指示していなかったため、Monitor/ScheduleWakeupといった
# 内部ツール名やポーリング方式を書き連ねただけの、人間が読んでも次に何を
# すべきか分からない文面が投稿されていた（issue #161のコメントで発生。
# PR #163作成・CI成功済みだったにもかかわらず、コメントからはレビュー待ちで
# あることが読み取れなかった）。「最終応答が無編集で投稿される」という説明
# 自体はAGENT_RUNNER_COMMENT_MARKER_INSTRUCTIONに既にあるため重複させず、
# ここでは「人間向け報告として何を書くべきか」の指示のみを追加する。
# issue #350: 「作業結果」のCIの値について、PR作成直後（CI未開始）の`gh pr checks`の
# 「チェック0件」を「CIワークフローが無い」と取り違えて`未設定`と書き、CI結果を
# 確認しないままstatus:in-reviewへ遷移する誤判定が起きた（deep-tracker #135）。
# CIの有無は`.github/workflows/`の定義で判断し、結果が出るまではci-waitにする旨を明示する。
AGENT_RUNNER_FINAL_MESSAGE_INSTRUCTION = (
    "セッション終了時の最終応答はissueコメントとして{user_name}に投稿されます。"
    "{user_name}向けの状況報告であることを踏まえ、次の点を意識して書いてください。\n"
    "- needs-human-decisionラベルを付与した場合は、最終応答に"
    "「何について・なぜ{user_name}の判断が必要か」と「{user_name}が具体的に何をすればよいか」"
    "（例:「PR #163をレビューし、問題なければマージしてください」"
    "「A案/B案のどちらで進めるか選んでください」）を明記してください。\n"
    "- needs-human-decisionラベルを付与する場合は、{user_name}が答えるべき事項を、最終応答に"
    "次の書式の「判断が必要な事項」セクションとして必ず含めてください"
    "（ダッシュボードの返信画面がこのセクションをパースして番号付きで表示します。"
    "見出し文言・書式は変えないでください）。判断が不要な場合はこのセクションを出さないでください。\n"
    "  **判断が必要な事項**\n"
    "  1. 〇〇をA案／B案のどちらで進めるか\n"
    "     - A案: …\n"
    "     - B案: …\n"
    "  2. PR #163をレビューし、問題なければマージする\n"
    "- status:in-reviewラベルを付与して終える場合は、最終応答に次の書式の「作業結果」"
    "セクションを必ず含めてください（ダッシュボードのレビュー待ちカードがこのセクションを"
    "パースして表示します。見出し文言・各行の書式は変えないでください）。\n"
    "  **作業結果**\n"
    "  - CI: 完了\n"
    "  - レビュー: 指摘3件（対応済2件・未対応1件）\n"
    "  ※ CIの値は、CIが正常終了した場合は`完了`、PRに該当するCIワークフローが無い場合は"
    "`未設定`と書いてください。\n"
    "  ※ CIの有無は、`gh pr checks`や`statusCheckRollup`のチェック件数ではなく、"
    "`.github/workflows/`のワークフロー定義（対象ブランチ・`paths`等の条件にPRが該当するか）"
    "で判断してください。PR作成・push直後はCIが未開始でチェックが0件になるため、"
    "0件であることだけを理由に`未設定`と書かないでください。"
    "`未設定`と書けるのは、PRに該当するワークフローが`.github/workflows/`に存在しないことを"
    "確認できた場合に限ります。\n"
    "  ※ 該当するワークフローがある場合は、最新コミットでCIの実行が始まり成功したことを"
    "確認してから`完了`と書いてください。CI結果が出ていない間はstatus:in-reviewに遷移せず、"
    "status:in-progressのままCI完了待ち（ci-waitマーカー）としてターンを終えてください。"
    "確認できていないのに推測で`完了`・`未設定`と書かないでください。\n"
    "  ※ CI完了待ちから再開された後もチェックが0件のままの場合は、再度ci-waitマーカーを"
    "出さないでください（チェック0件は完了扱いで即座に再開されるため、待機が繰り返されます）。"
    "ワークフローの条件・Actionsの実行状況を調べ、CIが動かない原因が分からなければ"
    "needs-human-decisionへ遷移してください。\n"
    "  ※ レビューの値は、コードレビューを実施しなかった場合は`未実施`、実施した場合は"
    "`指摘X件（対応済X件・未対応X件）`の形で件数を書いてください（指摘0件なら"
    "`指摘0件（対応済0件・未対応0件）`）。\n"
    "  ※ 未対応の指摘がある場合は、その理由を最終応答の本文に書いてください。\n"
    "  ※ 承認前に{user_name}に判断してほしい事項がある場合は、上記の"
    "「判断が必要な事項」セクションを同じ書式で併記してください。\n"
    "- Monitor/ScheduleWakeupといった内部ツール名や、ポーリングの実装方法など、"
    "作業手順上の実装詳細は{user_name}向け報告に含めないでください。"
)


# issue #218: UI変更のレビュー用に、実装結果の見た目をissueコメントへ画像・動画で添付
# させる指示。`gh issue comment --attach`（gh v2.99.0以降）で添付したファイルは
# ダッシュボードのコメント表示（CommentViewer・返信引用）でも見られる。
AGENT_RUNNER_ATTACHMENT_INSTRUCTION = (
    "UI変更のレビューに実装結果の見た目が必要なときは、"
    "`gh issue comment {issue_number} --repo {repo} --attach <ファイル>` で"
    "画像・動画をissueに添付できます（ghコマンドがv2.99.0以上であること）。\n"
    "- 状態の比較や表示崩れの確認など静止画で足りる場合は、スクリーンショットを添付してください。"
    "動画は、アニメーション・ホバー・状態遷移・複数画面にまたがる操作など、動きを見せないと"
    "判断できない場合に限ります。無駄に動画を作らないでください。\n"
    "- 動画を作る場合は、Playwrightの`recordVideo`で`.webm`を録画する方法のみを使ってください"
    "（mp4/GIFへの変換、gif_creator、screencaptureは使いません）。録画にはPlaywright専用の"
    "ffmpegが必要です（`npx playwright-core install ffmpeg`）。\n"
    "- `--attach`で添付できるのは画像（png/jpg/jpeg/gif/svg）と動画（mp4/mov/webm）のみです。"
    "サイズ上限は画像・動画とも10MBなので、動画は短く・解像度を絞ってください。\n"
    "- 添付前に、APIキー・トークン・内部URLなどの秘匿情報が画面に映り込んでいないことを"
    "確認してください。"
    "Publicリポジトリでは誰でも添付ファイルを見られます。\n"
    "- 録画・撮影は、承認・返信・新規作成・保存などの書き込み系ボタンを押さず、"
    "読み取り専用の操作のみで行ってください。"
)


# issue #203前後（focara）: Agent Runnerの最終応答（「Agent Runner実行結果:」として
# issueコメントに無編集で投稿される）が途中から英語になる事象があった。`claude -p`
# では利用者のグローバルCLAUDE.md（回答言語ルール）が適用されず（docs/basic-design.md
# 3-1・issue #139）、`--append-system-prompt`にも回答言語の指定が無かったため、
# 言語がモデル任せになっていた。対象プロジェクトのCLAUDE.mdに言語指定が無くても
# 確実に日本語で書かせるため、ここで明示する。
AGENT_RUNNER_LANGUAGE_INSTRUCTION = (
    "{user_name}向けに書く文章は、特に指定がない限りすべて日本語で書いてください。"
    "対象は、最終応答（「Agent Runner実行結果:」としてissueコメントに投稿されます）、"
    "issueコメント、PRのタイトル・本文・コメント、コミットメッセージの説明文です。"
    "作業が長くなったり、ツール出力やコード・英語の資料を長く読んだ後でも、"
    "途中から英語に切り替えず最後まで日本語で書いてください。"
    "コード・コマンド・ファイル名・ラベル名・固有名詞・エラーメッセージの引用など、"
    "そのまま書くべきものは原文のままで構いません。"
)


# issue #238: 動作確認用にorchestrator・dashboardを別インスタンスで起動したAgent Runnerが、
# 停止時に名前・ポート指定のkillで運用中の他プロセスまで巻き込む事故を防ぐ指示。
# プロジェクトのCLAUDE.mdは対象リポジトリがproducer-desk以外だと読み込まれないため、
# `--append-system-prompt`側にも書く。
AGENT_RUNNER_DEV_INSTANCE_INSTRUCTION = (
    "動作確認のためにproducer-deskのorchestrator・dashboardを別インスタンスとして"
    "起動・停止する場合は、必ず`./bin/dev_instance.sh start`と`./bin/dev_instance.sh stop`を"
    "使ってください（producer-deskのworktreeでの作業時）。\n"
    "- このヘルパーは、空きポートの自動採番（運用インスタンスの既定ポート8787/3000は拒否）と、"
    "起動したプロセスグループの記録を行い、stopでは記録したプロセスグループだけを止めます。\n"
    "- `pkill` / `killall`、`lsof`・`netstat`等でポートからPIDを探してのkillなど、"
    "名前やポートでプロセスを探して止める操作は禁止します。運用インスタンスや他のworktreeの"
    "インスタンスは`ps`上で見分けがつかず、巻き込んで停止してしまうためです。\n"
    "- 確認用ダッシュボードは`NODE_ENV`を外して起動します（ヘルパー経由なら自動。"
    "`NODE_ENV=production`のままだと`next dev`が500になります）。\n"
    "- 確認用インスタンスは読み取り専用で、nosetech/producer-deskを対象にします。"
    "実issueには何も書き込まず（ディスパッチ・ラベル変更・コメント投稿・Slack通知なし）、"
    "書き込み系のボタン操作は失敗します。\n"
    "- 確認用ダッシュボードの設定ファイルは、`config/projects.yaml`等を直接置いたり"
    "書き換えたりせず、"
    "`bin/dev_instance.sh`が渡す環境変数（`PROJECTS_CONFIG_PATH`等）経由で参照させてください"
    "（運用インスタンスが読むファイルを触らないため）。\n"
    "- 画面の見た目を確認できなかった場合は、PRコメント・最終応答にその原因を明記してください。"
)


# issue #149: 上記7つの指示文は、ダッシュボードから編集できるようconfig/prompts.yaml
# （orchestrator/prompts.py）の上書きを許す。定数自体はコード内蔵のデフォルト値として
# 残し、上書きが無い・不正な場合のフォールバックとする。必須トークンは、オーケス
# トレータ側の処理（ラベル遷移判定・CI待ち再開・コメント監視）
# が依存する文字列で、編集で失われるとシステムが壊れるため保存時に検証する。
AGENT_RUNNER_PROMPT_SPECS: tuple[PromptSpec, ...] = (
    PromptSpec(
        key="label_instruction",
        title="状態ラベル遷移の指示",
        description=(
            "Agent Runner自身にghコマンドで状態ラベル（needs-human-decision / "
            "status:in-review）への遷移とCI待ちマーカーの出力を行わせる指示"
        ),
        default=AGENT_RUNNER_LABEL_INSTRUCTION,
        required_tokens=(
            RequiredToken(
                STATUS_NEEDS_HUMAN_DECISION,
                "{user_name}の判断が必要な場合に自己付与するラベル名。無いと判断待ち一覧に表示されません",
            ),
            RequiredToken(
                STATUS_IN_REVIEW,
                "作業完了時に自己付与するラベル名。無いとレビュー待ち一覧に表示されません",
            ),
            RequiredToken(
                '"pr_number"',
                "CI待ちマーカー本文のキー。無いとマーカーからPR番号を読み取れず、"
                "CI完了後の自動再開が行われません",
            ),
            RequiredToken(
                CI_WAIT_MARKER_PREFIX,
                "CI完了待ちの機械可読マーカー。無いとCI完了後の自動再開が行われず"
                "needs-human-decisionへ誤遷移します",
            ),
        ),
    ),
    PromptSpec(
        key="comment_marker_instruction",
        title="コメントマーカー付与の指示",
        description="issueへの自己投稿コメントにボットマーカーを付与させ、最終応答の扱いを伝える指示",
        default=AGENT_RUNNER_COMMENT_MARKER_INSTRUCTION,
        required_tokens=(
            RequiredToken(
                BOT_COMMENT_MARKER,
                "AI自身のコメントを示すマーカー。無いとAIのコメントが{user_name}の新規指示と誤認され、"
                "同一内容が無限に再ディスパッチされます",
            ),
        ),
    ),
    PromptSpec(
        key="pr_instruction",
        title="PR作成時の指示",
        description="プルリクエスト作成時に従わせる指示（現状はPR本文のissue参照記法）",
        default=AGENT_RUNNER_PR_INSTRUCTION,
    ),
    PromptSpec(
        key="final_message_instruction",
        title="最終応答の書き方の指示",
        description="最終応答が{user_name}向けのissueコメントになることを踏まえた書き方の指示",
        default=AGENT_RUNNER_FINAL_MESSAGE_INSTRUCTION,
    ),
    PromptSpec(
        key="language_instruction",
        title="回答言語の指示",
        description="最終応答・issueコメント・PR本文を日本語で書かせる指示（途中から英語になるのを防ぐ）",
        default=AGENT_RUNNER_LANGUAGE_INSTRUCTION,
    ),
    PromptSpec(
        key="attachment_instruction",
        title="画像・動画添付の指示",
        description="UI変更のレビュー用に、スクリーンショットや録画をissueコメントへ添付させる指示",
        default=AGENT_RUNNER_ATTACHMENT_INSTRUCTION,
    ),
    PromptSpec(
        key="dev_instance_instruction",
        title="動作確認用インスタンスの起動・停止の指示",
        description=(
            "動作確認用のorchestrator・dashboardをヘルパー経由で起動・停止させ、"
            "名前・ポート指定のkillで運用中のプロセスを巻き込むのを禁止する指示"
        ),
        default=AGENT_RUNNER_DEV_INSTANCE_INSTRUCTION,
    ),
)


def build_system_prompt(repo: str, issue_number: int, *, prompts_path: Path | None = None) -> str:
    """`--append-system-prompt`に渡す指示文を、現在の設定で組み立てる。

    起動のたびに`config/prompts.yaml`を読み直すため、保存した変更は次回の
    Agent Runner起動分から反映される（実行中のセッションには反映されない）。
    """
    overrides = load_overrides_safe(prompts_path)
    user_name = resolve_prompt_text(USER_NAME_SPEC, overrides)
    return "\n\n".join(
        render_prompt(
            resolve_prompt_text(spec, overrides),
            repo=repo,
            issue_number=issue_number,
            user_name=user_name,
        )
        for spec in AGENT_RUNNER_PROMPT_SPECS
    )


def build_claude_command(
    *,
    session_id: str,
    resume: bool,
    repo: str,
    issue_number: int,
    model: str | None = None,
) -> list[str]:
    """docs/basic-design.md 3-1の起動パラメータに従いコマンドを組み立てる。

    worktreeディレクトリの指定は本関数の責務外（呼び出し側でsubprocessのcwdに渡す）。
    プロンプト（指示内容）もコマンド引数には含めず、呼び出し側が子プロセスの標準入力に
    渡す。先頭が`-`/`--`のプロンプトを位置引数で渡すと`claude`CLIがオプションと解釈し
    `error: unknown option`で起動に失敗するため（issue #222）。
    """
    system_prompt = build_system_prompt(repo, issue_number)
    command = [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        # issue #49: `stream-json`はツール呼び出し・メッセージ単位でNDJSON（1行1JSON）
        # を逐次標準出力に書き出す。`-p`（非対話モード）で`stream-json`を使う場合、
        # CLIは`--verbose`の指定を必須とする。
        "--verbose",
        "--dangerously-skip-permissions",
        # `-p`（非対話モード）ではClaude in Chrome連携がデフォルト無効なため、
        # プロジェクト側のCLAUDE.md等でブラウザ操作ツールの利用を指示するだけでは
        # 実際には使えない。明示的に有効化する。
        "--chrome",
        "--append-system-prompt",
        system_prompt,
    ]
    if model is not None:
        # issue #176: (B) LiteLLM Proxy経由選択時、LiteLLM Proxy側のconfig.yaml
        # （model_list）で定義したモデルエイリアス名を明示的に指定する。LiteLLM
        # Proxyはこのエイリアス名でどのプロバイダ・モデルへ中継するかを解決する。
        command += ["--model", model]
    if resume:
        command += ["--resume", session_id]
    else:
        command += ["--session-id", session_id]
    return command


# issue #107: `ollama-bench`はオーケストレータ自身のvenv（`orchestrator/.venv`等）
# にのみインストールされたコンソールスクリプトだが、`claude -p`はAgent Runnerが
# 担当するプロジェクトのworktree（producer-desk自身とは別リポジトリのことが多い）を
# cwdに起動される。オーケストレータプロセスのPATHをそのまま継承させただけでは
# `ollama-bench`がPATH解決できず、プロジェクト側の指示（README.md参照）が
# 「command not found」で失敗し利用量が一切記録されない。解決結果は
# issue #292: `claude -p`（非対話モード）では`Artifact`ツールが既定で無効のため、
# `--chrome`と同様に明示的に有効化する（`run_agent_runner`が子プロセスの環境変数
# として渡す）。非公式の環境変数で、Claude Code v2.1.322で動作を確認した。
# 親プロセスに`CLAUDE_CODE_DISABLE_ARTIFACT`があると意図せず無効化されうるため、
# 子プロセスへは引き継がない。
ARTIFACT_ENABLE_ENV_VAR = "CLAUDE_CODE_ARTIFACT"
ARTIFACT_DISABLE_ENV_VAR = "CLAUDE_CODE_DISABLE_ARTIFACT"


# `run_agent_runner`が子プロセスの環境変数`OLLAMA_BENCH_PATH`に設定する
# （system promptへの埋め込みではなく環境変数にする理由は同定数の直前コメント参照）。
#
# 子プロセスのPATH自体を書き換える案は採らない。対象プロジェクトのworktree内で
# Agent Runnerが`python`/`pytest`/`ruff`等（対象プロジェクト自身のCLAUDE.mdの
# 開発ワークフローで使うもの）を呼んだ場合に、オーケストレータ自身のvenvに同名で
# 同梱されている`python`/`pytest`/`ruff`（`orchestrator/pyproject.toml`のdev依存）
# を誤ってPATH解決してしまい、対象プロジェクトのツールチェーンをサイレントに
# シャドーイングする恐れがあるため。
def _resolve_ollama_bench_path() -> str:
    # `.resolve()`は使わない。venvのpythonバイナリはHomebrew等が管理する実体への
    # symlinkであることが多く、解決すると`ollama-bench`が存在しない実体側のbin
    # ディレクトリ（例: Homebrew CellarのFrameworks/.../bin）を指してしまう。
    # `sys.executable`はvenv経由で起動された場合そのvenvのbinパスをそのまま
    # 報告するため、symlinkのまま親ディレクトリを使う。
    candidate = Path(sys.executable).parent / "ollama-bench"
    if candidate.exists():
        return str(candidate)
    found = shutil.which("ollama-bench")
    if found:
        return found
    logger.warning(
        "ollama-bench の絶対パスを解決できませんでした（sys.executable隣接・PATH"
        "いずれにも見つからず）。OLLAMA_BENCH_PATHにはバレのコマンド名を設定する"
        "ため、Agent Runnerのworktree側でPATH解決できず利用量が記録されない"
        "可能性があります。"
    )
    return "ollama-bench"


def _init_log_file(repo: str, issue_number: int, *, logs_dir: Path, timestamp: str) -> Path:
    """ログファイルを実行開始時点で作成する（issue #49）。

    以降は`_stream_process_output`がプロセスの標準出力を1行読むたびに都度
    このファイルへappendする。実行完了を待たずログが逐次伸びていくことで、
    `tail -f`での実行中の進捗確認を可能にする。
    """
    log_dir = logs_dir / repo
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{timestamp}.log"
    log_path.write_text(f"issue: #{issue_number}\n", encoding="utf-8")
    return log_path


def cleanup_old_agent_logs(repo_log_dir: Path, retention_days: int, now: NowFn) -> None:
    """保持日数を超えて更新されていないAgent Runner個別実行ログを削除する。

    mtime基準で判定する。`_stream_process_output`は1行書くたびに`flush()`する
    ため、実行中のファイルは常にmtimeが「今」に近い状態を保つ。ファイル名に
    埋め込まれた実行開始時刻ではなくmtimeで判定することで、実行中のファイルは
    経過日数のカウントが始まらず、追加のフラグ管理（`DispatchQueue.is_active()`
    の参照等）なしに「実行中は保護・完了後は経過日数で削除」を実現できる
    （issue #114）。書き込み中のファイルを日付境界で分割する仕組みではないため、
    「1実行＝1ファイル」の書き込み方式自体は変更しない。
    """
    if not repo_log_dir.is_dir():
        return

    cutoff = now().timestamp() - retention_days * 86400
    for log_path in repo_log_dir.glob("*.log"):
        if log_path.stat().st_mtime < cutoff:
            log_path.unlink()


def _write_error_log(
    repo: str, issue_number: int, error_message: str, *, logs_dir: Path, timestamp: str
) -> Path:
    log_path = _init_log_file(repo, issue_number, logs_dir=logs_dir, timestamp=timestamp)
    with log_path.open("a", encoding="utf-8") as log_file:
        log_file.write(error_message + "\n")
    return log_path


def _stream_process_output(process: subprocess.Popen, log_path: Path) -> str:
    """プロセスの標準出力を1行読むたびにログファイルへflushしながら全文を返す。

    `run_agent_runner`は`stderr=subprocess.STDOUT`でプロセスを起動するため、
    標準エラー出力もこのストリームに混在する（別スレッドでの並行読み取りは
    実装を複雑にする割に、取りこぼし防止という目的に対しては`STDOUT`への
    合流で十分なため採用しなかった）。
    """
    lines: list[str] = []
    assert process.stdout is not None
    with log_path.open("a", encoding="utf-8") as log_file:
        for line in process.stdout:
            log_file.write(line)
            log_file.flush()
            lines.append(line)
    return "".join(lines)


def _parse_result_payloads(stdout: str) -> list[dict]:
    """NDJSON（`stream-json`）出力から、`"type":"result"`イベントを出力順に全て取り出す。

    stderrが同一ストリームに合流しJSONとして解釈できない行が混ざり得るため、
    各行を個別にパースし解釈できない行はスキップする。
    """
    payloads: list[dict] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("type") == "result":
            payloads.append(data)
    return payloads


_MODEL_USAGE_KEYS = (
    "inputTokens",
    "outputTokens",
    "cacheCreationInputTokens",
    "cacheReadInputTokens",
    "costUSD",
)


# issue #375: `--resume`した実行の`modelUsage`/`total_cost_usd`は以前の実行分を含む
# セッションの累計（Claude Code 2.1.277以降）のため、そのまま記録すると二重計上になる。
# `model_usage_since_last_result`は「そのプロセスが直前の`result`以降（最初の`result`
# は起動以降）に数えた分」で復元された累計を含まないため、1回の実行の全`result`分を
# 合計すればその実行だけの利用量になる。
def _sum_model_usage_since_last_result(payloads: list[dict]) -> dict[str, dict] | None:
    """モデル別の今回の実行分を返す。どの`result`にもフィールドが無ければ`None`。"""
    deltas = [
        delta
        for payload in payloads
        if isinstance(delta := payload.get("model_usage_since_last_result"), dict)
    ]
    if not deltas:
        return None

    totals: dict[str, dict] = {}
    for delta in deltas:
        for model_name, stats in delta.items():
            if not isinstance(stats, dict):
                continue
            total = totals.setdefault(model_name, dict.fromkeys(_MODEL_USAGE_KEYS, 0))
            for key in _MODEL_USAGE_KEYS:
                total[key] += stats.get(key, 0) or 0
    return totals


def _extract_summary(payload: dict | None) -> str | None:
    result = payload.get("result") if payload else None
    return result if isinstance(result, str) else None


@dataclass
class _RunErrorInfo:
    is_error: bool
    api_error_status: int | None
    result_text: str | None
    limit_reset_text: str | None


# issue #146: 429到達時の異常終了通知（`_build_failure_comment`）でも、ここと
# 同じ`is_error`/`api_error_status`/`limit_reset_text`の抽出が必要になった。
# 2箇所で独立に同じ抽出ロジックを書くと、将来どちらか一方だけを変更した際に
# issueコメントとusage.dbの記録内容が食い違いかねないため、抽出処理自体を
# 共通化する。
def _classify_run_error(payload: dict | None) -> _RunErrorInfo:
    if payload is None:
        return _RunErrorInfo(
            is_error=False, api_error_status=None, result_text=None, limit_reset_text=None
        )

    is_error = bool(payload.get("is_error"))
    api_error_status = payload.get("api_error_status")
    result_text = payload.get("result")
    result_text = result_text if isinstance(result_text, str) else None

    limit_reset_text = None
    if is_error and api_error_status == 429 and result_text:
        limit_reset_text = parse_limit_reset_text(result_text) or result_text

    return _RunErrorInfo(
        is_error=is_error,
        api_error_status=api_error_status,
        result_text=result_text,
        limit_reset_text=limit_reset_text,
    )


# issue #60: `_extract_summary`は`result`フィールドしか使わず、`total_cost_usd`/
# `usage.*`/`modelUsage.*`を破棄していたため、利用量モニターに実データを
# 表示できなかった。ここでモデル別の利用量レコードに変換し、usage_store経由で
# 永続化する（正確な利用率%はこの経路では取得できないため、日単位の使用量記録に
# 転換する方針。docs/basic-design.md 2-2参照）。
def _extract_usage_records(
    payload: dict | None,
    *,
    repo: str,
    issue_number: int,
    run_model_usage: dict[str, dict] | None = None,
) -> list[UsageRecord]:
    """`run_model_usage`（今回の実行分）があれば、累計の`modelUsage`より優先する。"""
    if payload is None:
        return []

    error_info = _classify_run_error(payload)
    is_error = error_info.is_error
    error_message = error_info.result_text if is_error else None

    common_error_fields = {
        "is_error": is_error,
        "api_error_status": error_info.api_error_status,
        "error_message": error_message,
        "limit_reset_text": error_info.limit_reset_text,
    }

    model_usage = payload.get("modelUsage") if run_model_usage is None else run_model_usage
    if isinstance(model_usage, dict) and model_usage:
        return [
            UsageRecord(
                repo=repo,
                issue_number=issue_number,
                model=model_name,
                input_tokens=int(stats.get("inputTokens", 0) or 0),
                output_tokens=int(stats.get("outputTokens", 0) or 0),
                cache_creation_input_tokens=int(stats.get("cacheCreationInputTokens", 0) or 0),
                cache_read_input_tokens=int(stats.get("cacheReadInputTokens", 0) or 0),
                total_cost_usd=stats.get("costUSD"),
                **common_error_fields,
            )
            for model_name, stats in model_usage.items()
            if isinstance(stats, dict)
        ]

    # 今回の実行分が空の場合に`usage`/`total_cost_usd`（累計）へ落とさない。
    usage = payload.get("usage") if run_model_usage is None else None
    if isinstance(usage, dict):
        model = payload.get("model")
        return [
            UsageRecord(
                repo=repo,
                issue_number=issue_number,
                model=model if isinstance(model, str) else "unknown",
                input_tokens=int(usage.get("input_tokens", 0) or 0),
                output_tokens=int(usage.get("output_tokens", 0) or 0),
                cache_creation_input_tokens=int(usage.get("cache_creation_input_tokens", 0) or 0),
                cache_read_input_tokens=int(usage.get("cache_read_input_tokens", 0) or 0),
                total_cost_usd=payload.get("total_cost_usd"),
                **common_error_fields,
            )
        ]

    if is_error:
        # リミット到達等でusage自体が空でも、リミット到達の事実は記録する。
        return [
            UsageRecord(
                repo=repo,
                issue_number=issue_number,
                model="unknown",
                input_tokens=0,
                output_tokens=0,
                **common_error_fields,
            )
        ]

    return []


# `note`/`reason`はAIの自由記述であり、値の中に偶然`-->`という部分文字列が
# 含まれる可能性がある。マーカー本文を素朴に`.*?-->`で非貪欲マッチすると、
# その位置で早期に閉じタグとみなしてしまい後続のJSONパースが壊れる恐れが
# あるため、キャプチャ対象を`{...}`（JSONオブジェクト）自体に絞り込む。
_LOCAL_LLM_USAGE_MARKER_PATTERN = re.compile(
    re.escape(LOCAL_LLM_USAGE_MARKER_PREFIX) + r"\s*(\{.*?\})\s*-->", re.DOTALL
)


# issue #86: 最終応答（`result`）に埋め込まれた機械可読マーカーからローカルLLM
# 活用状況の自己申告を抽出する。マーカー自体がプロジェクト側の指示
# による自己申告に依存するため、issue #78・#82・#84と同種の「AIが指示通りに
# 出力しない」リスクがある。マーカーが存在しない・JSONとしてパースできない場合は
# 例外を送出せず記録をスキップする（この機能の失敗でAgent Runnerの正常終了
# レスポンス自体を壊さないようにする）。
def _extract_local_llm_usage_report(
    payload: dict | None, *, repo: str, issue_number: int
) -> LocalLlmUsageReport | None:
    summary = _extract_summary(payload)
    if not summary:
        return None

    match = _LOCAL_LLM_USAGE_MARKER_PATTERN.search(summary)
    if match is None:
        return None

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        logger.warning(
            "issue %s#%d のローカルLLM活用マーカーをJSONとしてパースできませんでした。",
            repo,
            issue_number,
        )
        return None

    if not isinstance(data, dict):
        return None

    used = data.get("used")
    if not isinstance(used, bool):
        # `"used": "false"`のような文字列化された値が来ると`bool()`変換で
        # 誤って真になる（issue #78・#82・#84と同種のAI自己申告依存リスク）。
        # 真偽値リテラルで無ければ信頼できる自己申告とはみなさずスキップする。
        logger.warning(
            "issue %s#%d のローカルLLM活用マーカーの`used`が真偽値ではありません。",
            repo,
            issue_number,
        )
        return None

    return LocalLlmUsageReport(
        repo=repo,
        issue_number=issue_number,
        used=used,
        model=data.get("model"),
        task_type=data.get("task_type"),
        note_or_reason=data.get("note") or data.get("reason"),
    )


# issue #144: AGENT_RUNNER_PR_INSTRUCTIONで「PR本文にCloses #<issue番号>を
# 含めること」を指示しているが、これはAIの自己申告に委ねる運用であり、指示が守られず
# PR本文にissue番号への言及が一切無い場合（issue #82が対策したcross-referenceイベント
# 未生成のケースとは異なり、そもそも言及自体が存在しないため`resolve_pr_number`の
# フォールバック（OPEN PR全文検索）でも解決できない）を検知・補完する仕組みが無かった
# （issue #136 / PR #143で実際に発生）。issue #78の「ラベル遷移漏れをオーケストレータ側で
# 決定的に補完する」パターンを踏襲し、status:in-review到達時にPRのissue参照を検証する。
#
# この処理自体の失敗（`gh`/`git`呼び出しの一時的な失敗等）は、呼び出し元の
# `run_agent_runner`が`DispatchQueue._run_worker`（例外を捕捉せず、失敗すると
# ワーカースレッドが`self._running`から自身を除去できないまま停止し、以後その
# プロジェクトの全ディスパッチがキューに溜まったまま処理されなくなる）から
# 呼ばれるため、ここで捕捉せずに伝播させるとオーケストレータ全体を壊しかねない。
# PR参照の補完はあくまで「できれば直す」ベストエフォートの後始末であり、この
# 処理の成否がissueの状態遷移（既に`status:in-review`に到達済み）自体を左右する
# 必要は無いため、失敗時は警告ログに留めて握りつぶす。
def _ensure_pr_issue_reference(
    repo: str,
    issue_number: int,
    worktree_path: Path,
    *,
    resolve_pr_number_fn: ResolvePrNumberFn,
    get_current_branch_fn: GetCurrentBranchFn,
    find_open_pr_by_branch_fn: FindOpenPrByBranchFn,
    append_pr_issue_reference_fn: AppendPrIssueReferenceFn,
) -> None:
    """status:in-review到達時、issueに紐づくPRを解決できるか確認し、できなければ補完する。

    `resolve_pr_number_fn`（cross-referenceイベント・OPEN PR全文検索）のどちらでも
    解決できない場合、Agent Runnerセッション終了時点のworktreeのカレントブランチを
    headとするOPEN PRを検索し、見つかればPR本文へ`Closes #<issue番号>`を追記する。
    ブランチからも一意にPRを特定できない場合や`gh`/`git`呼び出し自体が失敗した場合は
    警告ログに留め、ラベル遷移等の強制操作は行わない（PR自体は既に作成されており
    issueの状態遷移自体は正しいため）。
    """
    try:
        if resolve_pr_number_fn(repo, issue_number) is not None:
            return

        branch = get_current_branch_fn(str(worktree_path))
        pr = find_open_pr_by_branch_fn(repo, branch)
        if pr is None:
            logger.warning(
                "issue %s#%d はstatus:in-reviewだがPRへのissue参照を解決できず、"
                "worktreeのカレントブランチ(%s)からも一意なOPEN PRを特定できませんでした。",
                repo,
                issue_number,
                branch,
            )
            return

        existing_body = pr.get("body") or ""
        if f"Closes #{issue_number}" in existing_body:
            # 前回の呼び出しで既に追記済みだが、GitHub側のcross-reference
            # イベント生成がまだ反映されておらず`resolve_pr_number_fn`が
            # 追いついていないだけのケース。二重追記を避けるため何もしない。
            return

        append_pr_issue_reference_fn(repo, pr["number"], issue_number, existing_body)
    except subprocess.CalledProcessError as e:
        logger.warning(
            "issue %s#%d のPR参照補完処理中にghまたはgitコマンドが失敗しました。（%s）",
            repo,
            issue_number,
            format_process_error(e),
            exc_info=True,
        )


def _has_open_pr_for_worktree(
    repo: str,
    worktree_path: Path,
    *,
    get_current_branch_fn: GetCurrentBranchFn,
    find_open_pr_by_branch_fn: FindOpenPrByBranchFn,
) -> bool:
    """worktreeのカレントブランチをheadとするオープンPRがあるかを返す（issue #274）。

    判定に失敗した場合（`gh`/`git`の失敗）はFalse（従来どおり判断待ちへ倒す）。
    """
    try:
        branch = get_current_branch_fn(str(worktree_path))
        return find_open_pr_by_branch_fn(repo, branch) is not None
    except subprocess.CalledProcessError as e:
        logger.warning(
            "オープンPRの有無の判定に失敗しました: %s（%s）",
            repo,
            format_process_error(e),
            exc_info=True,
        )
        return False


_FAILURE_COMMENT_ERROR_MAX_CHARS = 2000


# issue #146: プロセスが異常終了（returncode != 0）した際、原因を問わず一律で
# 「ログを見てください」という文面を投稿していた。この手の異常終了は大抵の場合
# APIリミット到達（429）が原因であり、`_extract_usage_records`（issue #60）が
# 既に検知している`is_error`/`api_error_status`をここでも参照し、429の場合は
# ログパスの代わりにリミット到達である旨と解除予定時刻を伝える。429以外の
# 異常終了（予期しない例外等）ではデバッグに必要なため従来通りログパスを含める。
def _format_reset_at(reset_at: datetime) -> str:
    local = reset_at.astimezone(JST)
    return f"{local.month}/{local.day} {local.hour:02d}:{local.minute:02d}"


@dataclass(frozen=True)
class LimitAutoResume:
    """利用リミット到達時の自動再開の設定（issue #331）。

    `previous_attempt`は、今回の実行が自動再開だった場合の連続回数（自動再開でなければ0）。
    """

    max_attempts: int
    previous_attempt: int = 0


def _build_failure_comment(
    payload: dict | None,
    *,
    returncode: int,
    log_path: Path,
    recorded_at: datetime | None = None,
    auto_resume: LimitAutoResume | None = None,
) -> str:
    error_info = _classify_run_error(payload)

    # `result`が空/非文字列で解除予定時刻等の情報が一切得られない場合、
    # ログパスを省いた文面では人間が調査する手がかりが無くなってしまうため、
    # 429以外の異常終了と同じ従来通りのログパス付きメッセージにフォールバックする。
    if error_info.is_error and error_info.api_error_status == 429 and error_info.limit_reset_text:
        base = (
            ":warning: Claude CodeのAPI利用リミットに達したため停止しました。"
            f"（{error_info.limit_reset_text}）"
        )
        # issue #331: 解除予定時刻を絶対時刻に変換できた場合だけ、自動再開のマーカーを付ける。
        # 変換できない場合は推測で時刻を補わず、従来どおり判断待ちのまま残す。
        if auto_resume is None or recorded_at is None:
            return base
        reset_at = parse_limit_reset_at(error_info.limit_reset_text, recorded_at)
        if reset_at is None:
            return base
        attempt = auto_resume.previous_attempt + 1
        if attempt > auto_resume.max_attempts:
            return (
                f"{base}\n\n連続の自動再開が上限（{auto_resume.max_attempts}回）に達したため、"
                "自動再開は行いません。解除後に返信で再開を指示してください。"
            )
        return (
            f"{base}\n\n:hourglass_flowing_sand: 解除予定の"
            f"{_format_reset_at(reset_at)}（JST）を過ぎたら、同じセッションで自動的に再開します。"
            "別のモデルで今すぐ再開する場合や、自動再開を取り消す場合はダッシュボードの"
            "判断待ちカードから操作してください。\n\n"
            f"{build_limit_wait_marker(reset_at, attempt)}"
        )

    base = f":warning: Agent Runnerが異常終了しました（終了コード: {returncode}）。"
    # issue #190: ログパスだけでは何が起きたか分からないため、取得できていれば
    # `result`のエラーメッセージ本文をコメントに含める（長大な場合は切り詰める）。
    error_text = (error_info.result_text or "").strip()
    if error_text:
        if len(error_text) > _FAILURE_COMMENT_ERROR_MAX_CHARS:
            error_text = (
                error_text[:_FAILURE_COMMENT_ERROR_MAX_CHARS] + "…（省略、詳細はログを参照）"
            )
        return f"{base}\n\nエラー内容: {error_text}\n\nログ: {log_path}"

    return f"{base}ログ: {log_path}"


def run_agent_runner(
    project: Project,
    issue_number: int,
    message: str,
    *,
    popen: PopenFn = subprocess.Popen,
    post_comment: PostCommentFn = gh_post_comment,
    get_labels: GetLabelsFn = gh_get_labels,
    add_label: AddLabelFn = gh_add_label,
    remove_label: RemoveLabelFn = gh_remove_label,
    logs_dir: Path = DEFAULT_LOGS_DIR,
    get_session_state_fn: GetSessionStateFn = store_get_session_state,
    persist_session_state_fn: PersistSessionStateFn = store_persist_session_state,
    clear_session_state_fn: ClearSessionStateFn = store_clear_session_state,
    resolve_session_guard_settings_fn: ResolveSessionGuardSettingsFn = (
        litellm_resolve_session_guard_settings
    ),
    record_usage_fn: RecordUsageFn = store_record_usage,
    record_local_llm_usage_report_fn: RecordLocalLlmUsageReportFn = (
        store_record_local_llm_usage_report
    ),
    now: NowFn = lambda: datetime.now(UTC),
    new_uuid: UuidFn = lambda: str(uuid.uuid4()),
    log_retention_days: int = DEFAULT_LOG_RETENTION_DAYS,
    resolve_pr_number_fn: ResolvePrNumberFn = gh_resolve_pr_number,
    get_current_branch_fn: GetCurrentBranchFn = gh_get_current_branch,
    find_open_pr_by_branch_fn: FindOpenPrByBranchFn = gh_find_open_pr_by_branch,
    append_pr_issue_reference_fn: AppendPrIssueReferenceFn = gh_append_pr_issue_reference,
    get_execution_override_fn: GetExecutionOverrideFn = store_get_execution_override,
    persist_execution_override_fn: PersistExecutionOverrideFn = store_persist_execution_override,
    check_litellm_health_fn: Callable[[str], bool] = litellm_is_healthy,
    build_litellm_env_fn: Callable[..., dict[str, str]] = litellm_build_env_overrides,
    litellm_base_url: str | None = None,
    litellm_api_key: str | None = None,
) -> AgentRunResult:
    """Claude Code CLIをワンショット実行し、結果をissueコメント・ログに反映する。

    セッションはissue単位（`get_session_state_fn`/`persist_session_state_fn`が
    `(repo, issue_number)`をキーに管理、[[docs/basic-design.md 3-1]]参照）で
    保持する。プロジェクト単位で1つのセッションを共有すると、あるissueが
    判断待ちで止まっている間に別issueが同じセッションで進行し、後から前者を
    resumeした際に後者issueの文脈を引きずってしまう（issue #32）。

    issue #189: `execution_mode: litellm_proxy`かつ、解決した`litellm_model`に
    対して`config/litellm_config.yaml`側で`max_session_tokens`/
    `max_session_turns`が設定されている場合（`resolve_session_guard_settings_fn`
    参照）、実行完了後に会話量・ターン数を評価し、閾値を超えていれば
    `clear_session_state_fn`でセッション状態を破棄する。次回ディスパッチは
    `get_session_state_fn`が`None`を返すため、Claude Code CLI自身の
    auto-compactionに頼らず新規セッションとして開始される。
    """
    # ログファイル名はJST基準（issue #114）。`now`自体は既定でUTCを返す
    # （record_usage_fn側のrecorded_at契約を維持するため、`now()`の戻り値
    # そのものは変更せずJSTへ変換するだけに留める）。
    timestamp = now().astimezone(JST).strftime("%Y%m%dT%H%M%S")
    worktree_path = Path(project.worktree_path)
    existing_state = get_session_state_fn(project.repo, issue_number)

    if not worktree_path.is_dir():
        error_message = f"worktreeが見つかりません: {project.worktree_path}"
        post_comment(
            project.repo, issue_number, f":warning: Agent Runner起動エラー\n{error_message}"
        )
        transition_label(
            project.repo,
            issue_number,
            STATUS_NEEDS_HUMAN_DECISION,
            get_labels=get_labels,
            add_label=add_label,
            remove_label=remove_label,
        )
        log_path = _write_error_log(
            project.repo, issue_number, error_message, logs_dir=logs_dir, timestamp=timestamp
        )
        cleanup_old_agent_logs(logs_dir / project.repo, log_retention_days, now)
        return AgentRunResult(
            repo=project.repo,
            issue_number=issue_number,
            exit_code=-1,
            log_path=log_path,
            session_id=existing_state.session_id if existing_state else "",
            success=False,
        )

    resume = existing_state is not None
    session_id = existing_state.session_id if existing_state else new_uuid()
    turn_number = (existing_state.turn_count if existing_state else 0) + 1

    # issue #176: 実行手段（(A) Claude Code CLI直利用／(B) LiteLLM Proxy経由）を
    # 都度上書き指令→issue単位の保存済み上書き→プロジェクトのデフォルト設定の
    # 優先順位で解決する（docs/basic-design.md 4章）。`message`から都度上書き
    # ディレクティブ（`/model ...`）を取り除いたものを実際のプロンプトとして使う。
    execution_settings, message = resolve_execution_settings(
        project,
        project.repo,
        issue_number,
        message,
        get_execution_override_fn=get_execution_override_fn,
        persist_execution_override_fn=persist_execution_override_fn,
    )

    resolved_base_url = (
        litellm_base_url if litellm_base_url is not None else litellm_resolve_base_url()
    )
    resolved_api_key = litellm_api_key if litellm_api_key is not None else litellm_resolve_api_key()

    if (
        execution_settings.execution_mode == EXECUTION_MODE_LITELLM_PROXY
        and not check_litellm_health_fn(resolved_base_url)
    ):
        # LiteLLM Proxyプロセスが落ちている・応答しない場合は(A) Claude Code CLI
        # 直利用へ自動フォールバックする（needs-human-decisionへは倒さない。
        # LiteLLM Proxyは実行手段の選択肢の一つに過ぎず、プロセスの一時的な不調で
        # 自走タスクの進行自体を止める必要はないため。永続化済みの都度上書き・
        # プロジェクト設定自体は変更せず、次回ディスパッチでは改めてLiteLLM Proxy
        # への接続を試みる）。
        logger.warning(
            "%s#%d: LiteLLM Proxy(%s)が応答しないため、Claude Code CLI直利用に"
            "フォールバックします。",
            project.repo,
            issue_number,
            resolved_base_url,
        )
        post_comment(
            project.repo,
            issue_number,
            ":warning: LiteLLM Proxyに接続できなかったため、今回はClaude Code CLI"
            "直利用にフォールバックして実行します。",
        )
        execution_settings = ExecutionSettings(
            execution_mode=EXECUTION_MODE_CLAUDE_CODE, litellm_model=None
        )

    env_overrides = build_litellm_env_fn(
        execution_settings, base_url=resolved_base_url, api_key=resolved_api_key
    )

    command = build_claude_command(
        session_id=session_id,
        resume=resume,
        repo=project.repo,
        issue_number=issue_number,
        model=execution_settings.litellm_model
        if execution_settings.execution_mode == EXECUTION_MODE_LITELLM_PROXY
        else None,
    )

    log_path = _init_log_file(project.repo, issue_number, logs_dir=logs_dir, timestamp=timestamp)
    # issue #107: プロジェクト側の指示が参照する`$OLLAMA_BENCH_PATH`を
    # 子プロセス（`claude -p`、およびそのBashツールが起動するシェル）の環境変数として
    # 渡す。PATH自体は書き換えず、この1変数だけを追加する。
    #
    # issue #176: (A) Claude Code CLI直利用時（LiteLLM Proxy疎通不能時のフォール
    # バックを含む）は、オーケストレータ自身のプロセス環境に`ANTHROPIC_BASE_URL`/
    # `ANTHROPIC_AUTH_TOKEN`が（手動検証の残骸等で）たまたま設定されていても、
    # それらを子プロセスへ素通しせず必ず除去する。これらのキーは`os.environ`から
    # 継承させず、`env_overrides`（(B)選択時のみ設定される）経由でのみ与えられる
    # ようにすることで、フォールバック処理が意図せず無効化される事態を防ぐ。
    base_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", ARTIFACT_DISABLE_ENV_VAR)
    }
    env = {
        **base_env,
        "OLLAMA_BENCH_PATH": _resolve_ollama_bench_path(),
        ARTIFACT_ENABLE_ENV_VAR: "1",
        **env_overrides,
    }
    process = popen(
        command,
        cwd=str(worktree_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
    )
    # issue #222: プロンプトは標準入力で渡す。標準出力を読み始める前に閉じて、
    # 子プロセスの入力待ちを解消する。
    process.stdin.write(message)
    process.stdin.close()
    stdout_text = _stream_process_output(process, log_path)
    returncode = process.wait()

    success = returncode == 0
    payloads = _parse_result_payloads(stdout_text)
    payload = payloads[-1] if payloads else None
    run_model_usage = _sum_model_usage_since_last_result(payloads)
    if resume and payload is not None and run_model_usage is None:
        logger.warning(
            "%s#%d: resultにmodel_usage_since_last_resultが無いため、利用量をセッション"
            "累計のmodelUsageで記録します（過大になる可能性があります）。",
            project.repo,
            issue_number,
        )
    usage_records = _extract_usage_records(
        payload, repo=project.repo, issue_number=issue_number, run_model_usage=run_model_usage
    )
    if usage_records:
        record_usage_fn(usage_records, now=now)

    local_llm_usage_report = _extract_local_llm_usage_report(
        payload, repo=project.repo, issue_number=issue_number
    )
    if local_llm_usage_report is not None:
        record_local_llm_usage_report_fn(local_llm_usage_report, now=now)

    if success:
        summary = (
            _extract_summary(payload)
            or "(実行結果の要約を取得できませんでした。ログを参照してください。)"
        )
        post_comment(project.repo, issue_number, f"Agent Runner実行結果:\n{summary}")

        # issue #78: プロセスは正常終了（exit 0）したが、Agent Runnerが
        # AGENT_RUNNER_LABEL_INSTRUCTIONの自己申告ラベル遷移を怠るケースが
        # あり、その場合`success = True`のこの分岐しか通らないため放置される
        # と判断待ちが宙に浮く（issue #70で発生）。正常終了時、issueは必ず
        # 「PR作成済み（status:in-review）」「人間への確認が必要
        # （needs-human-decision）」のいずれかに到達している設計のため、
        # status:in-progressのまま変化がなければ常に異常とみなし、
        # needs-human-decisionへ強制的にフォールバックさせる。
        #
        # issue #173: ただし、CI完了待ちのためAGENT_RUNNER_LABEL_INSTRUCTIONの
        # 指示通り意図的にstatus:in-progressのまま終了したケース（最終応答に
        # CI_WAIT_MARKER_PREFIXマーカーが含まれる）は、上記の「ラベル遷移漏れ」
        # とは区別し、この強制フォールバックをスキップする。CI完了の検知と
        # 後続処理の自動再開はorchestrator.ci_watcherのポーリングに委ねる。
        current_labels = get_labels(project.repo, issue_number)
        if STATUS_IN_PROGRESS in current_labels:
            if extract_ci_wait_marker(summary) is None:
                # issue #274: 作業ブランチに紐づくオープンPRがある場合は、既存PRへの
                # 追加pushだけで終えて自己申告遷移を怠ったケースとみなし、
                # レビュー待ちへ遷移させる（PRが無い場合のみ判断待ち）。
                has_open_pr = _has_open_pr_for_worktree(
                    project.repo,
                    worktree_path,
                    get_current_branch_fn=get_current_branch_fn,
                    find_open_pr_by_branch_fn=find_open_pr_by_branch_fn,
                )
                transition_label(
                    project.repo,
                    issue_number,
                    STATUS_IN_REVIEW if has_open_pr else STATUS_NEEDS_HUMAN_DECISION,
                    get_labels=get_labels,
                    add_label=add_label,
                    remove_label=remove_label,
                )
                if has_open_pr:
                    _ensure_pr_issue_reference(
                        project.repo,
                        issue_number,
                        worktree_path,
                        resolve_pr_number_fn=resolve_pr_number_fn,
                        get_current_branch_fn=get_current_branch_fn,
                        find_open_pr_by_branch_fn=find_open_pr_by_branch_fn,
                        append_pr_issue_reference_fn=append_pr_issue_reference_fn,
                    )
        elif STATUS_IN_REVIEW in current_labels:
            _ensure_pr_issue_reference(
                project.repo,
                issue_number,
                worktree_path,
                resolve_pr_number_fn=resolve_pr_number_fn,
                get_current_branch_fn=get_current_branch_fn,
                find_open_pr_by_branch_fn=find_open_pr_by_branch_fn,
                append_pr_issue_reference_fn=append_pr_issue_reference_fn,
            )
    else:
        # issue #331: (A) Claude Code直利用で`limit_auto_resume`が有効なプロジェクトに限り、
        # 解除予定時刻に自動再開するためのマーカーを付ける。
        auto_resume = (
            LimitAutoResume(
                max_attempts=project.limit_auto_resume_max_attempts,
                previous_attempt=extract_limit_resume_attempt(message),
            )
            if project.limit_auto_resume
            and execution_settings.execution_mode == EXECUTION_MODE_CLAUDE_CODE
            else None
        )
        error_comment = _build_failure_comment(
            payload,
            returncode=returncode,
            log_path=log_path,
            recorded_at=now(),
            auto_resume=auto_resume,
        )
        post_comment(project.repo, issue_number, error_comment)
        transition_label(
            project.repo,
            issue_number,
            STATUS_NEEDS_HUMAN_DECISION,
            get_labels=get_labels,
            add_label=add_label,
            remove_label=remove_label,
        )

    # issue #189: (B) LiteLLM Proxy経由の小コンテキストローカルLLMは、Claude Code
    # CLI自身のauto-compactionに頼れない（発火が実際のモデル容量より大幅に遅れる）。
    # 正常終了した回に限り会話量・ターン数を評価し、閾値超過時は次回ディスパッチから
    # セッションをリセットする（`clear_session_state_fn`でセッション状態を破棄し、
    # 次回`get_session_state_fn`がNoneを返すことで自然に新規セッションになる）。
    reset_session = False
    if execution_settings.execution_mode == EXECUTION_MODE_LITELLM_PROXY and success:
        # issue #189フォローアップ: max_session_tokens/max_session_turnsは
        # 「そのモデルがどれだけの会話量を扱えるか」という、litellm_params.num_ctx
        # と同じ関心事のため、プロジェクト単位のconfig/projects.yamlではなく
        # num_ctxと同じconfig/litellm_config.yamlのmodel_info（モデル単位）で
        # 管理する（resolve_session_guard_settings_fn参照）。
        guard_settings = resolve_session_guard_settings_fn(execution_settings.litellm_model)
        context_tokens = read_latest_context_tokens(
            resolve_transcript_path(worktree_path, session_id)
        )
        token_exceeded = (
            guard_settings.max_session_tokens is not None
            and context_tokens is not None
            and context_tokens >= guard_settings.max_session_tokens
        )
        turn_exceeded = (
            guard_settings.max_session_turns is not None
            and turn_number >= guard_settings.max_session_turns
        )
        reset_session = token_exceeded or turn_exceeded
        if reset_session:
            if token_exceeded:
                reason = (
                    f"コンテキスト量が上限（{context_tokens}/{guard_settings.max_session_tokens}"
                    "トークン）に達した"
                )
            else:
                reason = (
                    f"ターン数が上限（{turn_number}/{guard_settings.max_session_turns}回）に達した"
                )
            post_comment(
                project.repo,
                issue_number,
                f":arrows_counterclockwise: セッションの{reason}ため、"
                "次回の指示ではセッションをリセットして新規に開始します。"
                "これまでの進捗は上記コメント・issue履歴を参照してください。",
            )

    if reset_session:
        clear_session_state_fn(project.repo, issue_number)
    else:
        persist_session_state_fn(
            project.repo,
            issue_number,
            SessionState(session_id=session_id, turn_count=turn_number),
        )

    cleanup_old_agent_logs(logs_dir / project.repo, log_retention_days, now)
    return AgentRunResult(
        repo=project.repo,
        issue_number=issue_number,
        exit_code=returncode,
        log_path=log_path,
        session_id=session_id,
        success=success,
    )
