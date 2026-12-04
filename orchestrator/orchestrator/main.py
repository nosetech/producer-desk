"""オーケストレータのエントリポイント。

config/projects.yaml を読み込み、5分間隔のポーリングループをバックグラウンド
スレッドで起動しつつ、ダッシュボードとの内部API（docs/basic-design.md 2-2・2-3）を
メインスレッドで待ち受ける。ディスパッチキューに投入された指示は、Agent Runner
（Claude Code CLIのワンショット実行、docs/basic-design.md 3章）に渡される。
"""

from __future__ import annotations

import functools
import logging
import os
import threading
from datetime import timedelta

from orchestrator.agent_runner import run_agent_runner
from orchestrator.aggregation import AggregatedState
from orchestrator.ci_watcher import CiWaitTracker, process_ci_waiting_issues
from orchestrator.close_watcher import close_finished_issues
from orchestrator.comment_watcher import CommentTracker, process_new_comments
from orchestrator.config import (
    Project,
    is_read_only,
    load_ci_wait_timeout_hours,
    load_dashboard_settings,
    load_github_token,
    load_litellm_health_timeout_seconds,
    load_log_retention_days,
    load_poll_closed_issue_limit,
    load_polling_failure_alert_threshold,
    load_polling_interval_seconds,
    load_projects,
    resolve_github_token,
)
from orchestrator.dispatch_queue import DispatchFn, DispatchQueue
from orchestrator.github_client import (
    create_issue_with_attachments as gh_create_issue_with_attachments,
)
from orchestrator.github_client import get_pr_status_check_rollup as gh_get_pr_status_check_rollup
from orchestrator.github_client import gh_issue_create_supports_attach, gh_supports_attach
from orchestrator.github_client import list_issues as gh_list_issues
from orchestrator.github_client import post_comment as gh_post_comment
from orchestrator.issue_plan import PlanRunner, execution_env, generate_plan
from orchestrator.labels import gh_add_label, gh_get_labels, gh_remove_label
from orchestrator.limit_watcher import process_limit_waiting_issues
from orchestrator.litellm_proxy import is_healthy as litellm_is_healthy
from orchestrator.litellm_proxy import resolve_api_key as litellm_resolve_api_key
from orchestrator.litellm_proxy import resolve_base_url as litellm_resolve_base_url
from orchestrator.logging_config import configure_logging
from orchestrator.media_uploads import cleanup_after_run, cleanup_stale_uploads
from orchestrator.plan_jobs import PlanJobStore
from orchestrator.polling import run_polling_loop
from orchestrator.polling_health import (
    PollingHealth,
    PollingHealthNotifier,
    run_health_watchdog,
)
from orchestrator.process_title import apply_process_name
from orchestrator.server import DEFAULT_PORT, StateStore, make_server
from orchestrator.slack_notifier import DecisionNotifier, PlanNotifier, ReviewNotifier

logger = logging.getLogger(__name__)

# 環境変数 ORCHESTRATOR_PORT でbindポートを上書きできる。既に本番用インスタンスが
# 稼働中の状態でAgent Runner自身が動作確認のために別インスタンスを起動する際、
# ポート衝突を避けるために使う（CLAUDE.md「開発ワークフロー」参照）。
PORT_ENV = "ORCHESTRATOR_PORT"


def _make_dispatch_fn(
    projects: list[Project],
    log_retention_days: int,
    litellm_health_timeout_seconds: float,
    plan_runner_ref: list[PlanRunner],
) -> DispatchFn:
    projects_by_repo = {project.repo: project for project in projects}

    def dispatch_fn(repo: str, issue_number: int, message: str) -> None:
        if issue_number < 0:
            # issue #287: 負の番号は計画生成ジョブ（実issueではない）。
            plan_runner_ref[0].run_job(issue_number)
            return
        try:
            run_agent_runner(
                projects_by_repo[repo],
                issue_number,
                message,
                log_retention_days=log_retention_days,
                check_litellm_health_fn=lambda base_url: litellm_is_healthy(
                    base_url, timeout=litellm_health_timeout_seconds
                ),
            )
        finally:
            # issue #301: ダッシュボードから添付された画像・動画の一時ファイルは、
            # Agent Runnerの実行が終わったら（成否を問わず）削除する。
            cleanup_after_run(message)

    return dispatch_fn


def _make_generate_plan_fn(litellm_health_timeout_seconds: float):
    """issue #287: 計画生成（`generate_plan`）に、プロジェクト設定の実行手段を反映させる。"""

    def generate_plan_fn(
        project, request, previous_plan=None, instruction=None, model_override=None
    ):
        return generate_plan(
            project,
            request,
            previous_plan,
            instruction,
            model_override=model_override,
            litellm_env_fn=lambda p, o: execution_env(
                p,
                o,
                health_check=lambda url: litellm_is_healthy(
                    url, timeout=litellm_health_timeout_seconds
                ),
                base_url=litellm_resolve_base_url(),
                api_key=litellm_resolve_api_key(),
            ),
        )

    return generate_plan_fn


def main() -> None:
    log_retention_days = load_log_retention_days()
    configure_logging(retention_days=log_retention_days)
    # issue #332: ps上で他のpythonプロセスと判別できるようにする（警告をログに残すため
    # configure_logging()の直後に行う）。
    apply_process_name()

    projects = load_projects()

    # issue #241: 動作確認用インスタンスが実プロジェクトを対象にしても、実issueへの
    # ディスパッチ・ラベル変更・コメント投稿・Slack通知が起きないようにする。
    read_only = is_read_only()
    if read_only:
        logger.warning(
            "読み取り専用モードで起動します。ディスパッチ・GitHubへの書き込み・Slack通知は行いません"
        )

    # issue #218: Privateリポジトリを管理対象にするため、config/projects.yamlの
    # github_tokenを`gh`コマンド（Agent Runnerの子プロセス含む）と添付ファイルの
    # プロキシ取得に使う。環境変数GH_TOKENはghの既存認証より優先される。
    github_token = load_github_token()
    if github_token:
        os.environ["GH_TOKEN"] = github_token
        logger.info("config/projects.yamlのgithub_tokenを使用します")

    # issue #268: github_token未設定でも、GH_TOKEN/GITHUB_TOKEN・`gh auth token`の
    # 認証済みトークンで添付ファイル（Privateリポジトリ）を取得できるようにする。
    attachment_token, token_source = resolve_github_token(github_token)
    if attachment_token:
        logger.info("添付ファイルの取得に使うトークン: %s", token_source)
    else:
        logger.warning(
            "添付ファイル取得用のGitHubトークンが見つかりません。Privateリポジトリの"
            "添付画像は表示できません（github_token設定またはgh auth loginが必要）"
        )

    attach_supported = gh_supports_attach()
    if attach_supported is False:
        logger.warning(
            "ghコマンドがv2.99.0未満のため、Agent Runnerによる`gh issue comment --attach`"
            "（画像・動画の添付、issue #218）と、ダッシュボードからの画像・動画添付"
            "（issue #301）は使えません。ghをアップデートしてください。"
        )
    # issue #301: `gh issue create`が`--attach`に未対応なら、作成後に添付付きコメントを投稿する。
    create_supports_attach = attach_supported is not False and gh_issue_create_supports_attach()
    removed_uploads = cleanup_stale_uploads()
    if removed_uploads:
        logger.info("取り残した添付の一時ファイルを%d件削除しました", removed_uploads)

    # タイミング系設定（issue #201）。不正値はここで起動時エラーにする。
    polling_interval_seconds = load_polling_interval_seconds()
    ci_wait_timeout_hours = load_ci_wait_timeout_hours()
    litellm_health_timeout_seconds = load_litellm_health_timeout_seconds()
    dashboard_settings = load_dashboard_settings()
    # issue #360: ポーリングのClosed取得件数・連続失敗の通知閾値。不正値は起動時エラー。
    poll_closed_issue_limit = load_poll_closed_issue_limit()
    polling_failure_alert_threshold = load_polling_failure_alert_threshold()
    logger.info(
        "有効なタイミング設定: polling_interval_seconds=%s ci_wait_timeout_hours=%s "
        "litellm_health_timeout_seconds=%s dashboard=%s poll_closed_issue_limit=%s "
        "polling_failure_alert_threshold=%s",
        polling_interval_seconds,
        ci_wait_timeout_hours,
        litellm_health_timeout_seconds,
        dashboard_settings,
        poll_closed_issue_limit,
        polling_failure_alert_threshold,
    )
    list_issues = functools.partial(gh_list_issues, closed_limit=poll_closed_issue_limit)

    if not projects:
        logger.error("config/projects.yaml にプロジェクトが登録されていません。")
        return

    logger.info("%d件のプロジェクトを読み込みました:", len(projects))
    for project in projects:
        logger.info("  - %s (%s)", project.repo, project.worktree_path)

    store = StateStore()
    stop_event = threading.Event()
    plan_runner_ref: list[PlanRunner] = []
    dispatch_queue = DispatchQueue(
        dispatch_fn=_make_dispatch_fn(
            projects, log_retention_days, litellm_health_timeout_seconds, plan_runner_ref
        )
    )
    plan_store = PlanJobStore()
    plan_notifier = PlanNotifier()
    plan_runner = PlanRunner(
        dispatch_queue,
        plan_store,
        # 読み取り専用モードではSlack通知しない（issue #299）。
        on_finished=None if read_only else plan_notifier.notify,
    )
    plan_runner_ref.append(plan_runner)
    comment_tracker = CommentTracker()
    ci_wait_tracker = CiWaitTracker()
    decision_notifier = DecisionNotifier()
    review_notifier = ReviewNotifier()
    polling_health = PollingHealth()
    health_notifier = PollingHealthNotifier(
        polling_health,
        interval_seconds=polling_interval_seconds,
        failure_threshold=polling_failure_alert_threshold,
    )

    def on_issues_fetched(issues_by_repo: dict) -> None:
        if read_only:
            return
        close_finished_issues(
            issues_by_repo,
            get_labels=gh_get_labels,
            add_label=gh_add_label,
            remove_label=gh_remove_label,
        )
        process_new_comments(
            issues_by_repo,
            comment_tracker,
            get_labels=gh_get_labels,
            add_label=gh_add_label,
            remove_label=gh_remove_label,
            dispatch_queue=dispatch_queue,
        )
        # issue #173: CI完了待機のため意図的にstatus:in-progressのまま終了した
        # issueについて、対象PRのCI完了を検知したらAgent Runnerを自動再開する
        # （検知できずタイムアウトした場合はneeds-human-decisionへフェイルセーフ）。
        process_ci_waiting_issues(
            issues_by_repo,
            ci_wait_tracker,
            get_labels=gh_get_labels,
            add_label=gh_add_label,
            remove_label=gh_remove_label,
            get_pr_status_check_rollup=gh_get_pr_status_check_rollup,
            dispatch_queue=dispatch_queue,
            post_comment=gh_post_comment,
            ci_wait_timeout=timedelta(hours=ci_wait_timeout_hours),
        )
        # issue #331: 利用リミット待ちで判断待ちになったissueを、解除予定時刻を過ぎたら
        # 同じセッションで自動再開する。
        process_limit_waiting_issues(
            issues_by_repo,
            get_labels=gh_get_labels,
            add_label=gh_add_label,
            remove_label=gh_remove_label,
            dispatch_queue=dispatch_queue,
        )

    def on_update(state: AggregatedState) -> None:
        store.set(state)
        # issue #299: inboxでなくなった項目（クローズ・昇格）に紐づく計画ジョブを破棄する。
        # 読み取り専用モードでも、ローカルの一時データの整理なので行う必要はない（書き込み系）。
        if not read_only:
            for project_status in state.project_status:
                plan_store.prune_inbox(
                    project_status.repo, {item.number for item in project_status.inbox}
                )
        if read_only:
            return
        decision_notifier.notify_new_decisions(state)
        review_notifier.notify_new_reviews(state)

    polling_thread = threading.Thread(
        target=run_polling_loop,
        kwargs={
            "projects": projects,
            "interval_seconds": polling_interval_seconds,
            "on_update": on_update,
            "list_issues": list_issues,
            "on_issues_fetched": on_issues_fetched,
            "is_dispatch_active": dispatch_queue.is_active,
            "stop_event": stop_event,
            "health": polling_health,
        },
        daemon=True,
    )
    polling_thread.start()
    if not read_only:
        # ポーリングスレッドが停止・停滞しても検知できるよう別スレッドで監視する（issue #279）
        threading.Thread(
            target=run_health_watchdog,
            args=(health_notifier, stop_event),
            daemon=True,
        ).start()

    port = int(os.environ.get(PORT_ENV, DEFAULT_PORT))
    server = make_server(
        store,
        projects=projects,
        dispatch_queue=dispatch_queue,
        port=port,
        dashboard_settings=dashboard_settings,
        list_issues=list_issues,
        github_token=attachment_token,
        read_only=read_only,
        attach_supported=attach_supported,
        create_issue_with_attachments=(
            gh_create_issue_with_attachments if create_supports_attach else None
        ),
        polling_health=polling_health,
        polling_interval_seconds=polling_interval_seconds,
        plan_runner=plan_runner,
        plan_store=plan_store,
        generate_plan_fn=_make_generate_plan_fn(litellm_health_timeout_seconds),
    )
    logger.info(
        "APIサーバーを起動しました: http://%s:%s/api/state",
        server.server_address[0],
        server.server_address[1],
    )
    try:
        server.serve_forever()
    finally:
        stop_event.set()
        server.shutdown()


if __name__ == "__main__":
    main()
