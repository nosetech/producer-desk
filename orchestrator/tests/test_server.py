"""orchestrator.server の単体テスト。実際にループバックでHTTPリクエストを送って検証する。"""

from __future__ import annotations

import io
import json
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from orchestrator.aggregation import (
    STATUS_COUNT_KEYS,
    AggregatedState,
    IssueSummary,
    PrCandidate,
    ProjectStatus,
)
from orchestrator.config import EXECUTION_MODE_CLAUDE_CODE, EXECUTION_MODE_LITELLM_PROXY, Project
from orchestrator.dispatch_queue import DispatchQueue
from orchestrator.github_client import IssuePage
from orchestrator.labels import (
    INBOX_LABEL,
    STATUS_CLOSED,
    STATUS_IN_PROGRESS,
    STATUS_IN_REVIEW,
    STATUS_NEEDS_HUMAN_DECISION,
    STATUS_TODO,
)
from orchestrator.prompts import PromptStorageError
from orchestrator.server import ProgressStore, StateStore, make_server
from orchestrator.usage_store import DailyModelUsage, LimitStatus

PROJECT_A = Project(repo="nosetech/project-a", worktree_path="/tmp/project-a")


class FakeLabels:
    def __init__(self, initial: dict[int, set[str]] | None = None) -> None:
        self.labels_by_issue: dict[int, set[str]] = initial or {}

    def get_labels(self, repo: str, issue_number: int) -> set[str]:
        return set(self.labels_by_issue.get(issue_number, set()))

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.labels_by_issue.setdefault(issue_number, set()).add(label)

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.labels_by_issue.setdefault(issue_number, set()).discard(label)


class FakeComments:
    def __init__(self) -> None:
        self.posted: list[tuple[str, int, str]] = []

    def post_comment(self, repo: str, issue_number: int, body: str) -> None:
        self.posted.append((repo, issue_number, body))


def _pr_candidate(number: int) -> PrCandidate:
    return PrCandidate(number=number, title="PR", url=f"https://github.com/o/r/pull/{number}")


class FakeReviewMerge:
    def __init__(
        self,
        pr_number: int | None,
        *,
        candidates: list[PrCandidate] | None = None,
        branch: str = "feature/issue-1-something",
    ) -> None:
        self.candidates = (
            candidates
            if candidates is not None
            else ([] if pr_number is None else [_pr_candidate(pr_number)])
        )
        self.branch = branch
        self.merge_calls: list[tuple[str, int]] = []
        self.close_calls: list[tuple[str, int]] = []
        self.get_pr_branch_calls: list[tuple[str, int]] = []
        self.delete_branch_calls: list[tuple[str, str]] = []
        self.sync_worktree_calls: list[tuple[str, str]] = []

    def list_linked_prs(self, repo: str, issue_number: int) -> list[PrCandidate]:
        return self.candidates

    def merge_pr(self, repo: str, pr_number: int) -> None:
        self.merge_calls.append((repo, pr_number))

    def close_issue(self, repo: str, issue_number: int) -> None:
        self.close_calls.append((repo, issue_number))

    def get_pr_branch(self, repo: str, pr_number: int) -> str:
        self.get_pr_branch_calls.append((repo, pr_number))
        return self.branch

    def delete_branch(self, repo: str, branch: str) -> None:
        self.delete_branch_calls.append((repo, branch))

    def sync_worktree(self, worktree_path: str, branch: str) -> None:
        self.sync_worktree_calls.append((worktree_path, branch))


class FakeIssueCreator:
    def __init__(self, start_number: int = 100) -> None:
        self._next = start_number
        self.created: list[tuple[str, str, str]] = []

    def create_issue(self, repo: str, title: str, body: str) -> int:
        self.created.append((repo, title, body))
        number = self._next
        self._next += 1
        return number


def _recording_dispatch_queue() -> tuple[
    DispatchQueue, list[tuple[str, int, str]], threading.Event
]:
    calls: list[tuple[str, int, str]] = []
    event = threading.Event()

    def dispatch_fn(repo: str, issue_number: int, message: str) -> None:
        calls.append((repo, issue_number, message))
        event.set()

    return DispatchQueue(dispatch_fn=dispatch_fn), calls, event


def _empty_issue_page(repo: str, **kwargs) -> IssuePage:
    return IssuePage(
        issues=[],
        next_cursor=None,
        has_more=False,
        counts={},
        inbox=None if kwargs.get("cursor") else [],
    )


def _run_server(store: StateStore, **kwargs) -> tuple:
    # list_issuesを指定しないテストは、instruct/create_issue成功後の同期state再取得
    # （issue #70）で実際の`gh`コマンドを叩かないよう、空リストを返すフェイクを既定にする。
    kwargs.setdefault("list_issues", lambda repo: [])
    # 判断待ちissueでもPR候補を解決するため（issue #270）、`gh pr list`も実際には叩かない。
    # オープン中マイルストーン取得（issue #308）も実際の`gh api`は叩かない。
    kwargs.setdefault("list_open_milestones", lambda repo: [])
    kwargs.setdefault("list_repo_labels", lambda repo: [])
    kwargs.setdefault("list_linked_prs", lambda repo, n: [])
    # issue一覧のページ取得（issue #352）も実際の`gh api graphql`は叩かない。
    kwargs.setdefault("list_issue_page", _empty_issue_page)
    server = make_server(store, host="127.0.0.1", port=0, **kwargs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _get(server, path: str) -> tuple[int, dict]:
    host, port = server.server_address[0], server.server_address[1]
    with urllib.request.urlopen(f"http://{host}:{port}{path}") as response:
        return response.status, json.loads(response.read())


def _get_allow_error(server, path: str) -> tuple[int, dict]:
    try:
        return _get(server, path)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _post(server, path: str, payload: dict) -> tuple[int, dict]:
    host, port = server.server_address[0], server.server_address[1]
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"http://{host}:{port}{path}",
        data=data,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _patch(server, path: str, payload: dict) -> tuple[int, dict]:
    host, port = server.server_address[0], server.server_address[1]
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"http://{host}:{port}{path}",
        data=data,
        method="PATCH",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_get_settings_returns_dashboard_settings() -> None:
    settings = {
        "issue_cache_ttl_seconds": 120.0,
        "dashboard_poll_interval_seconds": 10.0,
        "sync_tick_interval_seconds": 5.0,
    }
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        dashboard_settings=settings,
    )
    try:
        status, body = _get(server, "/api/settings")
        assert status == 200
        assert body == settings
    finally:
        server.shutdown()


def test_state_store_returns_none_before_any_update() -> None:
    store = StateStore()

    assert store.get() is None


def test_state_store_returns_latest_set_state() -> None:
    store = StateStore()
    state = AggregatedState(decisions=[], project_status=[])

    store.set(state)

    assert store.get() is state


def test_get_api_state_returns_empty_lists_before_first_poll() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, body = _get(server, "/api/state")
        assert status == 200
        assert body == {
            "decisions": [],
            "reviews": [],
            "project_status": [],
            "status_counts": dict.fromkeys(STATUS_COUNT_KEYS, 0),
            "last_polled_at": None,
        }
    finally:
        server.shutdown()


def test_get_api_state_returns_latest_aggregated_state() -> None:
    store = StateStore()
    store.set(
        AggregatedState(
            decisions=[
                IssueSummary(
                    repo="nosetech/project-a",
                    number=1,
                    title="t",
                    labels=["needs-human-decision"],
                    comments=[],
                    updated_at="2026-08-01T00:00:00Z",
                )
            ],
            project_status=[
                ProjectStatus(
                    repo="nosetech/project-a",
                    label="needs-human-decision",
                    number=1,
                    title="t",
                )
            ],
        )
    )
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, body = _get(server, "/api/state")
        assert status == 200
        assert body["decisions"][0]["number"] == 1
        assert body["project_status"][0]["label"] == "needs-human-decision"
    finally:
        server.shutdown()


def test_get_api_state_includes_dispatch_queue_snapshot_per_project() -> None:
    store = StateStore()
    store.set(
        AggregatedState(
            project_status=[ProjectStatus(repo="nosetech/project-a")],
            issues_by_repo={
                "nosetech/project-a": [
                    IssueSummary(
                        repo="nosetech/project-a",
                        number=1,
                        title="t1",
                        labels=["status:in-progress"],
                        comments=[],
                        updated_at="2026-08-01T00:00:00Z",
                    )
                ]
            },
        )
    )
    started = threading.Event()
    release = threading.Event()

    def dispatch_fn(repo: str, issue_number: int, message: str) -> None:
        started.set()
        release.wait(timeout=2)

    dispatch_queue = DispatchQueue(dispatch_fn=dispatch_fn)
    dispatch_queue.enqueue("nosetech/project-a", 1, "m")
    assert started.wait(timeout=2)
    dispatch_queue.enqueue("nosetech/project-a", 7, "m")
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        _, body = _get(server, "/api/state")
        queue = body["project_status"][0]["queue"]
        assert queue["running"] == {
            "number": 1,
            "title": "t1",
            "label": "status:in-progress",
            "kind": "issue",
            "plan_job_id": None,
            "inbox_issue_number": None,
            "plan_revising": False,
        }
        assert queue["waiting"] == [
            {
                "number": 7,
                "title": None,
                "label": None,
                "kind": "issue",
                "plan_job_id": None,
                "inbox_issue_number": None,
                "plan_revising": False,
            }
        ]
        # キュー上の#1は理由の内訳に数えない（issue #272）。
        assert body["project_status"][0]["in_progress_breakdown"] == {
            "ci_waiting": 0,
            "orphaned": 0,
        }
    finally:
        release.set()
        server.shutdown()


def test_get_api_state_queue_includes_plan_jobs_in_fifo_order(tmp_path) -> None:
    """計画ジョブも実際のFIFO順で`queue`に載り、破棄済みのジョブは待機列に出ない（#335）。"""
    from orchestrator.issue_plan import IssuePlan, PlanRunner
    from orchestrator.plan_jobs import PlanJobStore

    store = StateStore()
    store.set(AggregatedState(project_status=[ProjectStatus(repo="nosetech/project-a")]))
    started = threading.Event()
    release = threading.Event()

    def dispatch_fn(repo: str, issue_number: int, message: str) -> None:
        started.set()
        release.wait(timeout=2)

    dispatch_queue = DispatchQueue(dispatch_fn=dispatch_fn)
    plan_store = PlanJobStore(tmp_path / "jobs.json")
    plan_runner = PlanRunner(dispatch_queue, plan_store)
    dispatch_queue.enqueue("nosetech/project-a", 1, "m")
    assert started.wait(timeout=2)
    kept = plan_store.create("nosetech/project-a", "ログイン画面を作る\n詳細", None, 42)
    dropped = plan_store.create("nosetech/project-a", "破棄する計画", None, None)
    plan_runner.enqueue(PROJECT_A, kept.id, lambda: IssuePlan("T", "B"))
    plan_runner.enqueue(PROJECT_A, dropped.id, lambda: IssuePlan("T", "B"))
    dispatch_queue.enqueue("nosetech/project-a", 7, "m")
    plan_store.delete(dropped.id)
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        plan_runner=plan_runner,
        plan_store=plan_store,
    )
    try:
        _, body = _get(server, "/api/state")
        queue = body["project_status"][0]["queue"]
        assert queue["running"]["number"] == 1
        assert [(e["kind"], e["title"]) for e in queue["waiting"]] == [
            ("plan", "ログイン画面を作る"),
            ("issue", None),
        ]
        assert queue["waiting"][0]["plan_job_id"] == kept.id
        assert queue["waiting"][0]["inbox_issue_number"] == 42
        assert queue["waiting"][1]["number"] == 7
    finally:
        release.set()
        server.shutdown()


def test_get_api_usage_returns_daily_usage_and_no_current_limit() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    daily = [
        DailyModelUsage(
            date="2026-08-09",
            model="claude-sonnet-5",
            input_tokens=1000,
            output_tokens=200,
            total_cost_usd=0.5,
        ),
        DailyModelUsage(
            date="2026-08-09",
            model="deepseek-coder-v2:16b",
            input_tokens=3000,
            output_tokens=800,
            total_cost_usd=0.0,
        ),
    ]
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        daily_model_usage=lambda: daily,
        current_limit_status=lambda: None,
    )
    try:
        status, body = _get(server, "/api/usage")
        assert status == 200
        assert body["currentLimit"] is None
        assert body["daily"] == [
            {
                "date": "2026-08-09",
                "model": "claude-sonnet-5",
                "input_tokens": 1000,
                "output_tokens": 200,
                "total_cost_usd": 0.5,
            },
            {
                "date": "2026-08-09",
                "model": "deepseek-coder-v2:16b",
                "input_tokens": 3000,
                "output_tokens": 800,
                "total_cost_usd": 0.0,
            },
        ]
    finally:
        server.shutdown()


def test_get_api_usage_returns_current_limit_status_when_present() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    limit_status = LimitStatus(
        repo="nosetech/project-a",
        issue_number=12,
        recorded_at="2026-08-09T04:00:00+00:00",
        api_error_status=429,
        error_message="You've hit your session limit · resets 1pm (Asia/Tokyo)",
        reset_at_text="resets 1pm (Asia/Tokyo)",
    )
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        daily_model_usage=lambda: [],
        current_limit_status=lambda: limit_status,
    )
    try:
        status, body = _get(server, "/api/usage")
        assert status == 200
        assert body["currentLimit"]["repo"] == "nosetech/project-a"
        assert body["currentLimit"]["reset_at_text"] == "resets 1pm (Asia/Tokyo)"
    finally:
        server.shutdown()


def test_progress_store_set_get_clear() -> None:
    progress = ProgressStore()

    assert progress.get("abc") is None

    progress.set("abc", "comment")
    assert progress.get("abc") == "comment"

    progress.set("abc", "label")
    assert progress.get("abc") == "label"

    progress.clear("abc")
    assert progress.get("abc") is None


def test_get_api_progress_returns_null_stage_for_unknown_id() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, body = _get(server, "/api/progress/does-not-exist")

        assert status == 200
        assert body == {"stage": None}
    finally:
        server.shutdown()


def test_instruct_progress_reports_stage_while_in_flight_and_clears_after() -> None:
    """段階表示（ComposerBar）向けの/api/progressが、処理中の実際の段階を反映し、
    完了後は破棄されることを検証する（擬似進行ではなくon_stageコールバック経由）。
    """
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_TODO}})
    comments = FakeComments()
    dispatch_queue, _, event = _recording_dispatch_queue()
    release_label_step = threading.Event()

    def blocking_get_labels(repo: str, issue_number: int) -> set[str]:
        release_label_step.wait(timeout=2)
        return labels.get_labels(repo, issue_number)

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=blocking_get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
    )
    try:
        responses: dict[str, tuple[int, dict]] = {}

        def do_post() -> None:
            responses["result"] = _post(
                server,
                "/api/projects/nosetech/project-a/issues/1/instruct",
                {"action": "instruct", "message": "進めて", "progressId": "req-1"},
            )

        poster = threading.Thread(target=do_post)
        poster.start()
        try:
            deadline = time.monotonic() + 2
            stage = None
            while time.monotonic() < deadline:
                _, body = _get(server, "/api/progress/req-1")
                stage = body["stage"]
                if stage == "comment":
                    break
                time.sleep(0.01)
            assert stage == "comment", "post_comment直後の段階がポーリングで観測できない"
        finally:
            release_label_step.set()
            poster.join(timeout=2)

        status, _ = responses["result"]
        assert status == 200
        assert event.wait(timeout=2)

        _, body = _get(server, "/api/progress/req-1")
        assert body == {"stage": None}
    finally:
        server.shutdown()


def test_instruct_progress_stays_available_while_refresh_store_runs() -> None:
    """`_refresh_store`（gh呼び出しを伴い数百ms〜数秒かかりうる）の実行中は、まだ
    クライアントへ応答していないため`/api/progress`が最後の段階を返し続ける必要が
    ある。以前は`handle_instruct`完了直後にprogress_storeをクリアしていたため、
    この間のポーリングが`stage: null`を観測し、段階表示が先頭の段階へ巻き戻って
    しまう不具合があった（ユーザー報告: 「worktreeを同期」完了後に「PRをマージ」が
    再度アクティブ表示される）。
    """
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_TODO}})
    comments = FakeComments()
    dispatch_queue, _, event = _recording_dispatch_queue()
    release_refresh = threading.Event()
    refresh_started = threading.Event()

    def blocking_list_issues(repo: str) -> list[IssueSummary]:
        refresh_started.set()
        release_refresh.wait(timeout=2)
        return []

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_issues=blocking_list_issues,
    )
    try:
        responses: dict[str, tuple[int, dict]] = {}

        def do_post() -> None:
            responses["result"] = _post(
                server,
                "/api/projects/nosetech/project-a/issues/1/instruct",
                {"action": "instruct", "message": "進めて", "progressId": "req-refresh"},
            )

        poster = threading.Thread(target=do_post)
        poster.start()
        try:
            assert refresh_started.wait(timeout=2), "_refresh_storeが開始されない"
            # handle_instruct自体は完了し最終段階(dispatch)まで記録済みだが、
            # _refresh_store実行中でまだ応答していないため段階は保持され続けるはず。
            _, body = _get(server, "/api/progress/req-refresh")
            assert body["stage"] == "dispatch"
        finally:
            release_refresh.set()
            poster.join(timeout=2)

        status, _ = responses["result"]
        assert status == 200
        assert event.wait(timeout=2)

        _, body = _get(server, "/api/progress/req-refresh")
        assert body == {"stage": None}
    finally:
        server.shutdown()


def test_create_issue_progress_reports_stage_while_in_flight_and_clears_after() -> None:
    store = StateStore()
    labels = FakeLabels()
    issue_creator = FakeIssueCreator()
    dispatch_queue, _, event = _recording_dispatch_queue()
    release_add_label = threading.Event()

    def blocking_add_label(repo: str, issue_number: int, label: str) -> None:
        release_add_label.wait(timeout=2)
        labels.add_label(repo, issue_number, label)

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=blocking_add_label,
        remove_label=labels.remove_label,
        create_issue=issue_creator.create_issue,
    )
    try:
        responses: dict[str, tuple[int, dict]] = {}

        def do_post() -> None:
            responses["result"] = _post(
                server,
                "/api/projects/nosetech/project-a/issues",
                {
                    "title": "新機能",
                    "prompt": "プロンプト本文",
                    "dispatch": "immediate",
                    "progressId": "req-2",
                },
            )

        poster = threading.Thread(target=do_post)
        poster.start()
        try:
            deadline = time.monotonic() + 2
            stage = None
            while time.monotonic() < deadline:
                _, body = _get(server, "/api/progress/req-2")
                stage = body["stage"]
                if stage == "issue":
                    break
                time.sleep(0.01)
            assert stage == "issue", "issue作成直後の段階がポーリングで観測できない"
        finally:
            release_add_label.set()
            poster.join(timeout=2)

        status, _ = responses["result"]
        assert status == 201
        assert event.wait(timeout=2)

        _, body = _get(server, "/api/progress/req-2")
        assert body == {"stage": None}
    finally:
        server.shutdown()


def test_unknown_path_returns_404() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, _ = _post(server, "/unknown", {})
        assert status == 404
    finally:
        server.shutdown()


def test_instruct_approve_posts_comment_transitions_label_and_dispatches() -> None:
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_NEEDS_HUMAN_DECISION}})
    comments = FakeComments()
    dispatch_queue, calls, event = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
    )
    try:
        status, body = _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )

        assert status == 200
        assert body["label"] == STATUS_IN_PROGRESS
        assert body["dispatched"] is True
        assert comments.posted == [("nosetech/project-a", 1, "承認します。進めてください。")]
        assert labels.labels_by_issue[1] == {STATUS_IN_PROGRESS}
        assert event.wait(timeout=2)
        assert calls == [("nosetech/project-a", 1, "承認します。進めてください。")]
    finally:
        server.shutdown()


def test_instruct_approve_refreshes_store_synchronously() -> None:
    """instruct成功直後にStateStoreが最新化され、5分間隔の背景ポーリングを待たない（issue #70）。"""
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_NEEDS_HUMAN_DECISION}})
    comments = FakeComments()
    dispatch_queue, _, event = _recording_dispatch_queue()

    def list_issues(repo: str) -> list[IssueSummary]:
        return [
            IssueSummary(
                repo=repo,
                number=2,
                title="次の判断待ち",
                labels=[STATUS_NEEDS_HUMAN_DECISION],
                comments=[],
                updated_at="2026-08-10T00:00:00Z",
            )
        ]

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_issues=list_issues,
    )
    try:
        assert store.get() is None

        status, _ = _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )

        assert status == 200
        assert event.wait(timeout=2)
        state = store.get()
        assert state is not None
        assert [d.number for d in state.decisions] == [2]
    finally:
        server.shutdown()


def test_instruct_approve_on_in_review_refreshes_store_synchronously() -> None:
    """承認直後の同期state再取得時点で、レビュー待ち一覧からカードが消えている必要がある。

    `list_issues`をラベルの実際の状態と連動させることで、`status:in-review`ラベルを
    `status:closed`へ遷移させ忘れると（=マージ・クローズはするがラベルを変えないと）
    このテストが失敗する回帰テストになっている（issue #70フォローアップ）。
    """
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_IN_REVIEW}})
    comments = FakeComments()
    review_merge = FakeReviewMerge(pr_number=33, branch="feature/issue-1-something")
    dispatch_queue, _, _ = _recording_dispatch_queue()

    def list_issues(repo: str) -> list[IssueSummary]:
        return [
            IssueSummary(
                repo=repo,
                number=1,
                title="レビュー待ちissue",
                labels=sorted(labels.labels_by_issue.get(1, set())),
                comments=[],
                updated_at="2026-08-10T00:00:00Z",
            )
        ]

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_linked_prs=review_merge.list_linked_prs,
        merge_pr=review_merge.merge_pr,
        close_issue=review_merge.close_issue,
        get_pr_branch=review_merge.get_pr_branch,
        delete_branch=review_merge.delete_branch,
        sync_worktree=review_merge.sync_worktree,
        list_issues=list_issues,
    )
    try:
        status, _ = _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )

        assert status == 200
        state = store.get()
        assert state is not None
        assert state.reviews == []
        assert review_merge.sync_worktree_calls == [
            (PROJECT_A.worktree_path, "feature/issue-1-something")
        ]
    finally:
        server.shutdown()


def test_instruct_approve_returns_200_even_if_store_refresh_fails() -> None:
    """state再取得の失敗は、既に成功している指示操作のレスポンスを損なわない（issue #70）。

    再取得はログ警告に留め、最新化は次回の背景ポーリング（5分間隔）に委ねる。
    """
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_NEEDS_HUMAN_DECISION}})
    comments = FakeComments()
    dispatch_queue, _, event = _recording_dispatch_queue()

    def failing_list_issues(repo: str) -> list[IssueSummary]:
        raise subprocess.CalledProcessError(1, ["gh", "issue", "list"])

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_issues=failing_list_issues,
    )
    try:
        status, body = _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )

        assert status == 200
        assert body["label"] == STATUS_IN_PROGRESS
        assert store.get() is None
        assert event.wait(timeout=2)
    finally:
        server.shutdown()


def test_instruct_reject_action_no_longer_supported() -> None:
    """rejectは設計から廃止済み（docs/basic-design.md 2-3、issue #55）。

    未知のactionと同様に400を返すことを保証し、意図せず復活しないようにする。
    """
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_NEEDS_HUMAN_DECISION}})
    comments = FakeComments()
    dispatch_queue, calls, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
    )
    try:
        status, body = _post(
            server,
            "/api/projects/nosetech/project-a/issues/1/instruct",
            {"action": "reject", "message": "設計を見直してください"},
        )

        assert status == 400
        assert "error" in body
        assert comments.posted == []
        assert labels.labels_by_issue[1] == {STATUS_NEEDS_HUMAN_DECISION}
        assert calls == []
    finally:
        server.shutdown()


def test_instruct_approve_on_in_review_merges_pr_and_skips_comment_and_dispatch() -> None:
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_IN_REVIEW}})
    comments = FakeComments()
    review_merge = FakeReviewMerge(pr_number=33, branch="feature/issue-1-something")
    dispatch_queue, calls, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_linked_prs=review_merge.list_linked_prs,
        merge_pr=review_merge.merge_pr,
        close_issue=review_merge.close_issue,
        get_pr_branch=review_merge.get_pr_branch,
        delete_branch=review_merge.delete_branch,
        sync_worktree=review_merge.sync_worktree,
    )
    try:
        status, body = _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )

        assert status == 200
        assert body["dispatched"] is False
        assert review_merge.merge_calls == [("nosetech/project-a", 33)]
        assert review_merge.close_calls == [("nosetech/project-a", 1)]
        assert review_merge.get_pr_branch_calls == [("nosetech/project-a", 33)]
        assert review_merge.delete_branch_calls == [
            ("nosetech/project-a", "feature/issue-1-something")
        ]
        assert comments.posted == []
        assert labels.labels_by_issue[1] == {STATUS_CLOSED}
        assert calls == []
        assert review_merge.sync_worktree_calls == [
            (PROJECT_A.worktree_path, "feature/issue-1-something")
        ]
    finally:
        server.shutdown()


def test_instruct_concurrent_requests_to_same_issue_are_rejected_with_409() -> None:
    """同一issueへの同時approve/instructリクエストは片方が409で拒否される（issue #111）。

    `status:in-review`への`approve`は`dispatch_queue`を経由せずPRマージ・issueクローズを
    同期的に直接実行するため、処理中に同一issueへの後続リクエストが割り込むと、
    ラベル遷移やコメント投稿が競合しうる。in-flightロックにより後続は409になる。
    """
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_IN_REVIEW}})
    comments = FakeComments()
    review_merge = FakeReviewMerge(pr_number=33, branch="feature/issue-1-something")

    started_event = threading.Event()
    release_event = threading.Event()

    def blocking_merge_pr(repo: str, pr_number: int) -> None:
        started_event.set()
        release_event.wait(timeout=2)
        review_merge.merge_pr(repo, pr_number)

    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_linked_prs=review_merge.list_linked_prs,
        merge_pr=blocking_merge_pr,
        close_issue=review_merge.close_issue,
        get_pr_branch=review_merge.get_pr_branch,
        delete_branch=review_merge.delete_branch,
        sync_worktree=review_merge.sync_worktree,
    )

    first_result: list[tuple[int, dict]] = []

    def do_first_request() -> None:
        first_result.append(
            _post(
                server,
                "/api/projects/nosetech/project-a/issues/1/instruct",
                {"action": "approve"},
            )
        )

    first_thread = threading.Thread(target=do_first_request)
    first_thread.start()
    try:
        assert started_event.wait(timeout=2)

        status, body = _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )

        assert status == 409
        assert "error" in body
    finally:
        release_event.set()
        first_thread.join(timeout=2)
        server.shutdown()

    assert first_result[0][0] == 200


def test_instruct_concurrent_requests_to_different_issues_are_not_blocked() -> None:
    """ロックはrepo+issue_number単位であり、別issueへの同時リクエストはブロックしない
    （issue #111）。"""
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_IN_REVIEW}, 2: {STATUS_NEEDS_HUMAN_DECISION}})
    comments = FakeComments()
    review_merge = FakeReviewMerge(pr_number=33, branch="feature/issue-1-something")

    started_event = threading.Event()
    release_event = threading.Event()

    def blocking_merge_pr(repo: str, pr_number: int) -> None:
        started_event.set()
        release_event.wait(timeout=2)
        review_merge.merge_pr(repo, pr_number)

    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_linked_prs=review_merge.list_linked_prs,
        merge_pr=blocking_merge_pr,
        close_issue=review_merge.close_issue,
        get_pr_branch=review_merge.get_pr_branch,
        delete_branch=review_merge.delete_branch,
        sync_worktree=review_merge.sync_worktree,
    )

    first_thread = threading.Thread(
        target=lambda: _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )
    )
    first_thread.start()
    try:
        assert started_event.wait(timeout=2)

        status, _ = _post(
            server, "/api/projects/nosetech/project-a/issues/2/instruct", {"action": "approve"}
        )

        assert status == 200
    finally:
        release_event.set()
        first_thread.join(timeout=2)
        server.shutdown()


def test_requests_to_different_projects_are_processed_concurrently() -> None:
    """あるプロジェクトの処理が長引いても、別プロジェクトのinstruct/create_issueは待たされない
    （issue #212）。プロセス全体で共有するロックではなく、repo+issue単位・プロジェクト単位の
    ロックのみで排他していることの確認。"""
    project_b = Project(repo="nosetech/project-b", worktree_path="/tmp/project-b")
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_IN_REVIEW}, 2: {STATUS_NEEDS_HUMAN_DECISION}})
    comments = FakeComments()
    review_merge = FakeReviewMerge(pr_number=33, branch="feature/issue-1-something")
    creator = FakeIssueCreator()

    started_event = threading.Event()
    release_event = threading.Event()

    def blocking_merge_pr(repo: str, pr_number: int) -> None:
        started_event.set()
        release_event.wait(timeout=5)
        review_merge.merge_pr(repo, pr_number)

    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A, project_b],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        create_issue=creator.create_issue,
        list_linked_prs=review_merge.list_linked_prs,
        merge_pr=blocking_merge_pr,
        close_issue=review_merge.close_issue,
        get_pr_branch=review_merge.get_pr_branch,
        delete_branch=review_merge.delete_branch,
        sync_worktree=review_merge.sync_worktree,
    )

    first_thread = threading.Thread(
        target=lambda: _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )
    )
    first_thread.start()
    try:
        assert started_event.wait(timeout=2)

        status, _ = _post(
            server, "/api/projects/nosetech/project-b/issues/2/instruct", {"action": "approve"}
        )
        assert status == 200

        status, _ = _post(
            server,
            "/api/projects/nosetech/project-b/issues",
            {"title": "t", "prompt": "p", "dispatch": "queued"},
        )
        assert status == 201
        assert [c[0] for c in creator.created] == ["nosetech/project-b"]
        # 別プロジェクトの処理が完了した時点でも、project-aのマージはまだ進行中。
        assert first_thread.is_alive()
    finally:
        release_event.set()
        first_thread.join(timeout=5)
        server.shutdown()


def test_instruct_approve_on_in_review_skips_worktree_sync_when_dispatch_running() -> None:
    """同じプロジェクトの別issueでAgent Runnerが実行中の場合、worktree同期をスキップする。

    実行中にworktreeを横から`git checkout`すると、実行中セッションの作業ディレクトリを
    書き換えてしまうため（issue #80）。
    """
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_IN_REVIEW}})
    comments = FakeComments()
    review_merge = FakeReviewMerge(pr_number=33, branch="feature/issue-1-something")

    release_event = threading.Event()
    started_event = threading.Event()

    def blocking_dispatch_fn(repo: str, issue_number: int, message: str) -> None:
        started_event.set()
        release_event.wait(timeout=2)

    dispatch_queue = DispatchQueue(dispatch_fn=blocking_dispatch_fn)
    dispatch_queue.enqueue("nosetech/project-a", 2, "別issueが実行中")
    assert started_event.wait(timeout=2)

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_linked_prs=review_merge.list_linked_prs,
        merge_pr=review_merge.merge_pr,
        close_issue=review_merge.close_issue,
        get_pr_branch=review_merge.get_pr_branch,
        delete_branch=review_merge.delete_branch,
        sync_worktree=review_merge.sync_worktree,
    )
    try:
        status, body = _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )

        assert status == 200
        assert body["dispatched"] is False
        assert review_merge.delete_branch_calls == [
            ("nosetech/project-a", "feature/issue-1-something")
        ]
        assert review_merge.sync_worktree_calls == []
    finally:
        release_event.set()
        server.shutdown()


def test_instruct_approve_on_in_review_without_linked_pr_returns_502() -> None:
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_IN_REVIEW}})
    comments = FakeComments()
    review_merge = FakeReviewMerge(pr_number=None)
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_linked_prs=review_merge.list_linked_prs,
        merge_pr=review_merge.merge_pr,
        close_issue=review_merge.close_issue,
    )
    try:
        status, body = _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )

        assert status == 502
        assert "error" in body
        assert review_merge.merge_calls == []
        assert review_merge.close_calls == []
    finally:
        server.shutdown()


def test_instruct_approve_with_multiple_candidates_returns_409_with_candidates() -> None:
    """issue #206: 対応PR候補が複数ある場合は自動マージせず409で候補を返す。"""
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_IN_REVIEW}})
    review_merge = FakeReviewMerge(
        pr_number=None, candidates=[_pr_candidate(33), _pr_candidate(40)]
    )
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        list_linked_prs=review_merge.list_linked_prs,
        merge_pr=review_merge.merge_pr,
        close_issue=review_merge.close_issue,
    )
    try:
        status, body = _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )

        assert status == 409
        assert body["code"] == "pr_selection_required"
        assert [c["number"] for c in body["pr_candidates"]] == [33, 40]
        assert review_merge.merge_calls == []
        assert review_merge.close_calls == []
    finally:
        server.shutdown()


def test_instruct_approve_with_pr_number_merges_selected_pr() -> None:
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_IN_REVIEW}})
    review_merge = FakeReviewMerge(
        pr_number=None, candidates=[_pr_candidate(33), _pr_candidate(40)]
    )
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        list_linked_prs=review_merge.list_linked_prs,
        merge_pr=review_merge.merge_pr,
        close_issue=review_merge.close_issue,
        get_pr_branch=review_merge.get_pr_branch,
        delete_branch=review_merge.delete_branch,
    )
    try:
        status, _ = _post(
            server,
            "/api/projects/nosetech/project-a/issues/1/instruct",
            {"action": "approve", "prNumber": 40},
        )

        assert status == 200
        assert review_merge.merge_calls == [("nosetech/project-a", 40)]
    finally:
        server.shutdown()


def test_instruct_approve_with_pr_number_outside_candidates_returns_400() -> None:
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_IN_REVIEW}})
    review_merge = FakeReviewMerge(pr_number=33)
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        list_linked_prs=review_merge.list_linked_prs,
        merge_pr=review_merge.merge_pr,
        close_issue=review_merge.close_issue,
    )
    try:
        status, _ = _post(
            server,
            "/api/projects/nosetech/project-a/issues/1/instruct",
            {"action": "approve", "prNumber": 99},
        )

        assert status == 400
        assert review_merge.merge_calls == []
        assert review_merge.close_calls == []
    finally:
        server.shutdown()


def test_instruct_approve_on_in_review_returns_200_even_if_branch_deletion_fails() -> None:
    """ブランチ削除の失敗はマージ・issueクローズの成功に影響しない（issue #72）。"""
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_IN_REVIEW}})
    comments = FakeComments()
    review_merge = FakeReviewMerge(pr_number=33, branch="feature/issue-1-something")

    def failing_delete_branch(repo: str, branch: str) -> None:
        review_merge.delete_branch_calls.append((repo, branch))
        raise subprocess.CalledProcessError(1, ["gh", "api"])

    dispatch_queue, calls, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_linked_prs=review_merge.list_linked_prs,
        merge_pr=review_merge.merge_pr,
        close_issue=review_merge.close_issue,
        get_pr_branch=review_merge.get_pr_branch,
        delete_branch=failing_delete_branch,
        sync_worktree=review_merge.sync_worktree,
    )
    try:
        status, body = _post(
            server, "/api/projects/nosetech/project-a/issues/1/instruct", {"action": "approve"}
        )

        assert status == 200
        assert body["dispatched"] is False
        assert review_merge.merge_calls == [("nosetech/project-a", 33)]
        assert review_merge.close_calls == [("nosetech/project-a", 1)]
        assert review_merge.delete_branch_calls == [
            ("nosetech/project-a", "feature/issue-1-something")
        ]
        assert calls == []
        assert review_merge.sync_worktree_calls == []
    finally:
        server.shutdown()


def test_instruct_missing_action_returns_400() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, _ = _post(server, "/api/projects/nosetech/project-a/issues/1/instruct", {})
        assert status == 400
    finally:
        server.shutdown()


def test_instruct_unknown_repo_returns_404() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, _ = _post(
            server, "/api/projects/nosetech/unknown-repo/issues/1/instruct", {"action": "approve"}
        )
        assert status == 404
    finally:
        server.shutdown()


def test_create_issue_immediate_dispatch() -> None:
    store = StateStore()
    labels = FakeLabels()
    issue_creator = FakeIssueCreator(start_number=42)
    dispatch_queue, calls, event = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        create_issue=issue_creator.create_issue,
    )
    try:
        status, body = _post(
            server,
            "/api/projects/nosetech/project-a/issues",
            {"title": "新機能", "prompt": "実装してください", "dispatch": "immediate"},
        )

        assert status == 201
        assert body["issue_number"] == 42
        assert body["dispatched"] is True
        assert issue_creator.created == [("nosetech/project-a", "新機能", "実装してください")]
        assert labels.labels_by_issue[42] == {STATUS_IN_PROGRESS}
        assert event.wait(timeout=2)
        assert calls == [("nosetech/project-a", 42, "実装してください")]
    finally:
        server.shutdown()


def test_create_issue_refreshes_store_synchronously() -> None:
    """create_issue成功直後にもStateStoreが最新化される（issue #70）。"""
    store = StateStore()
    labels = FakeLabels()
    issue_creator = FakeIssueCreator(start_number=42)
    dispatch_queue, _, event = _recording_dispatch_queue()

    def list_issues(repo: str) -> list[IssueSummary]:
        return [
            IssueSummary(
                repo=repo,
                number=42,
                title="新機能",
                labels=[STATUS_IN_PROGRESS],
                comments=[],
                updated_at="2026-08-10T00:00:00Z",
            )
        ]

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        create_issue=issue_creator.create_issue,
        list_issues=list_issues,
    )
    try:
        status, _ = _post(
            server,
            "/api/projects/nosetech/project-a/issues",
            {"title": "新機能", "prompt": "実装してください", "dispatch": "immediate"},
        )

        assert status == 201
        assert event.wait(timeout=2)
        state = store.get()
        assert state is not None
        assert [p.number for p in state.project_status] == [42]
    finally:
        server.shutdown()


def test_create_issue_queued_does_not_dispatch() -> None:
    store = StateStore()
    labels = FakeLabels()
    issue_creator = FakeIssueCreator(start_number=42)
    dispatch_queue, calls, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        create_issue=issue_creator.create_issue,
    )
    try:
        status, body = _post(
            server,
            "/api/projects/nosetech/project-a/issues",
            {"title": "新機能", "prompt": "実装してください", "dispatch": "queued"},
        )

        assert status == 201
        assert body["dispatched"] is False
        assert labels.labels_by_issue[42] == {STATUS_TODO}
        assert calls == []
    finally:
        server.shutdown()


def test_create_issue_invalid_dispatch_value_returns_400() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, _ = _post(
            server,
            "/api/projects/nosetech/project-a/issues",
            {"title": "t", "prompt": "p", "dispatch": "later"},
        )
        assert status == 400
    finally:
        server.shutdown()


# issue #299: AIによる計画のバックグラウンド実行API（issue-plans）。
def _plan_server(generate_plan_fn, tmp_path, **kwargs):
    from orchestrator.issue_plan import PlanRunner
    from orchestrator.plan_jobs import PlanJobStore

    runner_ref: list = []

    def dispatch_fn(repo, number, message):
        runner_ref[0].run_job(number)

    dispatch_queue = DispatchQueue(dispatch_fn)
    plan_store = PlanJobStore(tmp_path / "plan_jobs.json")
    runner_ref.append(PlanRunner(dispatch_queue, plan_store))
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        plan_runner=runner_ref[0],
        plan_store=plan_store,
        generate_plan_fn=generate_plan_fn,
        **kwargs,
    )
    return server, plan_store


def _post_status(server, path: str, payload: dict) -> tuple[int, dict]:
    try:
        return _post(server, path, payload)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _request(server, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    host, port = server.server_address[0], server.server_address[1]
    req = urllib.request.Request(
        f"http://{host}:{port}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _wait_plan(server, job_id: str, status: str) -> dict:
    import time

    path = f"/api/projects/nosetech/project-a/issue-plans/{job_id}"
    for _ in range(100):
        code, body = _request(server, "GET", path)
        if code == 200 and body["status"] == status:
            return body
        time.sleep(0.05)
    raise AssertionError(f"ジョブが{status}になりませんでした: {body}")


PLANS = "/api/projects/nosetech/project-a/issue-plans"


def test_issue_plan_submit_returns_202_immediately_and_result_is_stored(tmp_path) -> None:
    from orchestrator.issue_plan import IssuePlan

    seen: list = []

    def generate(project, request, previous_plan=None, instruction=None, model_override=None):
        seen.append((request, previous_plan, instruction))
        return IssuePlan("題", "本文")

    server, _ = _plan_server(generate, tmp_path)
    try:
        status, body = _request(
            server, "POST", PLANS, {"request": "やりたい", "inboxIssueNumber": 7}
        )

        assert status == 202 and body["status"] == "queued"
        job = _wait_plan(server, body["id"], "succeeded")
        assert job["result"] == {"title": "題", "body": "本文"}
        assert job["inboxIssueNumber"] == 7
        assert seen[0][0] == "やりたい"
        code, listing = _request(server, "GET", PLANS)
        assert code == 200 and [j["id"] for j in listing["jobs"]] == [body["id"]]
    finally:
        server.shutdown()


def test_issue_plan_revise_edit_retry_and_delete(tmp_path) -> None:
    from orchestrator.issue_plan import IssuePlan, PlanError

    calls: list = []

    def generate(project, request, previous_plan=None, instruction=None, model_override=None):
        calls.append((previous_plan, instruction))
        if instruction == "壊す":
            raise PlanError("解釈不可", code="parse")
        return IssuePlan("題" + str(len(calls)), "本文")

    server, store = _plan_server(generate, tmp_path)
    try:
        _, created = _request(server, "POST", PLANS, {"request": "x"})
        job_id = created["id"]
        _wait_plan(server, job_id, "succeeded")
        item = f"{PLANS}/{job_id}"

        # 直接編集
        status, edited = _request(server, "PATCH", item, {"title": "編集題", "body": "編集本文"})
        assert status == 200 and edited["result"]["title"] == "編集題"

        # 修正指示（失敗する指示）。直前の計画は残る
        status, _ = _request(server, "POST", f"{item}/revise", {"instruction": "壊す"})
        assert status == 202
        failed = _wait_plan(server, job_id, "failed")
        assert failed["error"]["code"] == "parse" and failed["result"]["title"] == "編集題"
        assert calls[-1][0].title == "編集題" and calls[-1][1] == "壊す"

        # 再試行は修正指示を引き継ぐ（履歴は増えない）
        status, _ = _request(server, "POST", f"{item}/retry")
        assert status == 202
        _wait_plan(server, job_id, "failed")
        assert calls[-1][1] == "壊す" and len(store.get(job_id).history) == 1

        # 失敗中の修正は不可、破棄は可
        assert _request(server, "POST", f"{item}/revise", {"instruction": "x"})[0] == 409
        assert _request(server, "DELETE", item)[0] == 200
        assert _request(server, "GET", item)[0] == 404
    finally:
        server.shutdown()


def test_issue_plan_validation_and_unknown_repo(tmp_path) -> None:
    server, _ = _plan_server(lambda *a, **k: None, tmp_path)
    try:
        assert _request(server, "POST", PLANS, {})[0] == 400
        assert _request(server, "POST", PLANS, {"request": "x", "inboxIssueNumber": "1"})[0] == 400
        assert (
            _request(server, "POST", "/api/projects/nosetech/nope/issue-plans", {"request": "x"})[0]
            == 404
        )
        assert _request(server, "GET", f"{PLANS}/abc123")[0] == 404
    finally:
        server.shutdown()


def test_issue_plan_write_operations_rejected_in_read_only_mode(tmp_path) -> None:
    server, store = _plan_server(lambda *a, **k: None, tmp_path, read_only=True)
    try:
        job = store.create("nosetech/project-a", "x", None, None)
        item = f"{PLANS}/{job.id}"
        assert _request(server, "POST", PLANS, {"request": "x"})[0] == 403
        assert _request(server, "POST", f"{item}/revise", {"instruction": "x"})[0] == 403
        assert _request(server, "PATCH", item, {"title": "a", "body": "b"})[0] == 403
        assert _request(server, "DELETE", item)[0] == 403
        assert _request(server, "GET", PLANS)[0] == 200  # 参照は可能
    finally:
        server.shutdown()


# issue #176: プロジェクトごとの実行手段デフォルト設定の永続化API
# （PATCH /api/projects/{repo}/settings）。docs/basic-design.md 4章参照。


def test_patch_project_settings_updates_execution_mode() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    project_a = Project(repo="nosetech/project-a", worktree_path="/tmp/project-a")
    updated_calls = []

    def fake_update(repo, execution_mode, litellm_model):
        updated_calls.append((repo, execution_mode, litellm_model))
        return Project(
            repo=repo,
            worktree_path="/tmp/project-a",
            execution_mode=execution_mode,
            litellm_model=litellm_model,
        )

    server, _ = _run_server(
        store,
        projects=[project_a],
        dispatch_queue=dispatch_queue,
        update_execution_settings=fake_update,
    )
    try:
        status, body = _patch(
            server,
            "/api/projects/nosetech/project-a/settings",
            {
                "execution_mode": EXECUTION_MODE_LITELLM_PROXY,
                "litellm_model": "ollama/qwen2.5-coder:7b",
            },
        )
        assert status == 200
        assert body == {
            "repo": "nosetech/project-a",
            "execution_mode": EXECUTION_MODE_LITELLM_PROXY,
            "litellm_model": "ollama/qwen2.5-coder:7b",
        }
        assert updated_calls == [
            ("nosetech/project-a", EXECUTION_MODE_LITELLM_PROXY, "ollama/qwen2.5-coder:7b")
        ]
        # サーバー起動時に読み込み済みのProjectインスタンスがその場で書き換わり、
        # 再起動を待たず次回ディスパッチから反映されること。
        assert project_a.execution_mode == EXECUTION_MODE_LITELLM_PROXY
        assert project_a.litellm_model == "ollama/qwen2.5-coder:7b"
    finally:
        server.shutdown()


def test_patch_project_settings_unknown_repo_returns_404() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, _ = _patch(
            server,
            "/api/projects/nosetech/unknown/settings",
            {"execution_mode": EXECUTION_MODE_CLAUDE_CODE},
        )
        assert status == 404
    finally:
        server.shutdown()


def test_patch_project_settings_invalid_execution_mode_returns_400() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()

    def fake_update(repo, execution_mode, litellm_model):
        raise ValueError(f"execution_modeが不正です: {execution_mode}")

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        update_execution_settings=fake_update,
    )
    try:
        status, body = _patch(
            server,
            "/api/projects/nosetech/project-a/settings",
            {"execution_mode": "bogus"},
        )
        assert status == 400
        assert "execution_mode" in body["error"]
    finally:
        server.shutdown()


def test_patch_project_settings_missing_execution_mode_returns_400() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, _ = _patch(server, "/api/projects/nosetech/project-a/settings", {})
        assert status == 400
    finally:
        server.shutdown()


def test_get_project_issues_returns_issues_with_status_and_orphan_flag() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    calls: list[dict] = []

    def fake_page(repo: str, **kwargs) -> IssuePage:
        calls.append(kwargs)
        return IssuePage(
            issues=[
                # 検索は更新日時順に並べて返す。サーバー側で並べ替えず、この順序を保つ。
                IssueSummary(
                    repo=repo,
                    number=1,
                    title="作業中の孤立issue",
                    labels=[STATUS_IN_PROGRESS, "bug"],
                    comments=[{"body": "c"}],
                    updated_at="2026-08-01T00:00:00Z",
                    milestone="v1.0",
                    comments_count=4,
                ),
                IssueSummary(
                    repo=repo,
                    number=2,
                    title="タグなし",
                    labels=[],
                    comments=[],
                    updated_at="2026-08-02T00:00:00Z",
                ),
                IssueSummary(
                    repo=repo,
                    number=3,
                    title="クローズ済み",
                    labels=[],
                    comments=[],
                    updated_at="2026-07-01T00:00:00Z",
                    state="CLOSED",
                ),
            ],
            next_cursor="NEXT",
            has_more=True,
            counts={"status:todo": 7},
            inbox=[
                IssueSummary(
                    repo=repo,
                    number=9,
                    title="メモ",
                    labels=["inbox"],
                    comments=[],
                    updated_at="2026-08-02T00:00:00Z",
                ),
                # 状態ラベル付きはinbox項目ではない（issue #288）。
                IssueSummary(
                    repo=repo,
                    number=10,
                    title="昇格済み",
                    labels=["inbox", "status:todo"],
                    comments=[],
                    updated_at="2026-08-02T00:00:00Z",
                ),
            ],
        )

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        list_issue_page=fake_page,
    )
    try:
        status, body = _get(server, "/api/projects/nosetech/project-a/issues?status=all")
        assert status == 200
        assert calls == [
            {
                "status": "all",
                "sort": "desc",
                "limit": 50,
                "cursor": None,
                "include_inbox": True,
            }
        ]
        assert body["repo"] == "nosetech/project-a"
        assert body["status"] == "all"
        assert [i["number"] for i in body["issues"]] == [1, 2, 3]
        assert body["next_cursor"] == "NEXT"
        assert body["has_more"] is True
        assert body["counts"] == {"status:todo": 7}
        assert [i["number"] for i in body["inbox"]] == [9]
        by_number = {i["number"]: i for i in body["issues"]}
        assert by_number[1]["label"] == STATUS_IN_PROGRESS
        assert by_number[1]["is_orphaned"] is True
        assert by_number[1]["comments_count"] == 4
        assert by_number[1]["milestone"] == "v1.0"
        assert by_number[1]["tags"] == ["bug"]
        assert by_number[2]["milestone"] is None
        assert by_number[2]["tags"] == []
        assert by_number[2]["label"] is None
        assert by_number[2]["is_orphaned"] is False
        assert by_number[2]["comments_count"] == 0
        assert by_number[3]["label"] == STATUS_CLOSED
        # テスト既定のフェイクはオープン中マイルストーン無し（issue #308）。
        assert body["open_milestones"] == []
    finally:
        server.shutdown()


def test_get_project_issues_passes_query_and_omits_extras_with_cursor() -> None:
    dispatch_queue, _, _ = _recording_dispatch_queue()
    calls: list[dict] = []

    def fake_page(repo: str, **kwargs) -> IssuePage:
        calls.append(kwargs)
        return _empty_issue_page(repo, **kwargs)

    server, _ = _run_server(
        StateStore(), projects=[PROJECT_A], dispatch_queue=dispatch_queue, list_issue_page=fake_page
    )
    try:
        status, body = _get(
            server,
            "/api/projects/nosetech/project-a/issues"
            "?status=status%3Aclosed&sort=asc&limit=80&cursor=Y3Vy",
        )
        assert status == 200
        # limitは上限50に丸める。
        assert calls == [
            {
                "status": "status:closed",
                "sort": "asc",
                "limit": 50,
                "cursor": "Y3Vy",
                "include_inbox": False,
            }
        ]
        assert "inbox" not in body
        assert "open_milestones" not in body
        assert "labels" not in body
    finally:
        server.shutdown()


def test_get_project_issues_omits_extras_when_meta_is_0() -> None:
    dispatch_queue, _, _ = _recording_dispatch_queue()
    calls: list[dict] = []
    milestone_calls: list[str] = []

    def fake_page(repo: str, **kwargs) -> IssuePage:
        calls.append(kwargs)
        return _empty_issue_page(repo, **kwargs)

    def fake_milestones(repo: str) -> list[str]:
        milestone_calls.append(repo)
        return []

    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        list_issue_page=fake_page,
        list_open_milestones=fake_milestones,
    )
    try:
        _, body = _get(server, "/api/projects/nosetech/project-a/issues?status=open&meta=0")
        assert calls[0]["include_inbox"] is False
        assert milestone_calls == []
        assert "inbox" not in body
        assert "labels" not in body
    finally:
        server.shutdown()


def test_get_project_issues_defaults_to_open_status() -> None:
    dispatch_queue, _, _ = _recording_dispatch_queue()
    calls: list[dict] = []

    def fake_page(repo: str, **kwargs) -> IssuePage:
        calls.append(kwargs)
        return _empty_issue_page(repo, **kwargs)

    server, _ = _run_server(
        StateStore(), projects=[PROJECT_A], dispatch_queue=dispatch_queue, list_issue_page=fake_page
    )
    try:
        _get(server, "/api/projects/nosetech/project-a/issues")
        assert calls[0]["status"] == "open"
    finally:
        server.shutdown()


@pytest.mark.parametrize("query", ["status=bogus", "sort=newest", "limit=abc", "limit=0"])
def test_get_project_issues_rejects_invalid_query(query: str) -> None:
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(StateStore(), projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, _ = _get_allow_error(server, f"/api/projects/nosetech/project-a/issues?{query}")
        assert status == 400
    finally:
        server.shutdown()


def test_list_project_issues_includes_open_milestones() -> None:
    dispatch_queue, _, _ = _recording_dispatch_queue()
    store = StateStore()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        list_open_milestones=lambda repo: ["v2.0.0"],
    )
    try:
        _, body = _get(server, "/api/projects/nosetech/project-a/issues")
        assert body["open_milestones"] == ["v2.0.0"]
    finally:
        server.shutdown()


def test_list_project_issues_falls_back_to_null_when_milestones_fail() -> None:
    dispatch_queue, _, _ = _recording_dispatch_queue()
    store = StateStore()

    def failing(repo: str) -> list[str]:
        raise subprocess.CalledProcessError(1, "gh")

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        list_open_milestones=failing,
    )
    try:
        status, body = _get(server, "/api/projects/nosetech/project-a/issues")
        assert status == 200
        assert body["open_milestones"] is None
    finally:
        server.shutdown()


def test_get_issue_detail_returns_detail() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    calls: list[tuple[str, int]] = []

    def fake_detail(repo: str, number: int) -> dict:
        calls.append((repo, number))
        return {"repo": repo, "number": number, "body": "本文", "comments": []}

    server, _ = _run_server(
        store, projects=[PROJECT_A], dispatch_queue=dispatch_queue, get_issue_detail=fake_detail
    )
    try:
        status, body = _get(server, "/api/projects/nosetech/project-a/issues/7")
        assert status == 200
        assert body["body"] == "本文"
        assert calls == [("nosetech/project-a", 7)]
    finally:
        server.shutdown()


def test_get_issue_detail_unknown_repo_returns_404() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, _ = _get_allow_error(server, "/api/projects/nosetech/unknown-repo/issues/7")
        assert status == 404
    finally:
        server.shutdown()


def test_get_issue_detail_returns_502_when_gh_fails() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()

    def failing(repo: str, number: int) -> dict:
        raise subprocess.CalledProcessError(1, "gh")

    server, _ = _run_server(
        store, projects=[PROJECT_A], dispatch_queue=dispatch_queue, get_issue_detail=failing
    )
    try:
        status, _ = _get_allow_error(server, "/api/projects/nosetech/project-a/issues/7")
        assert status == 502
    finally:
        server.shutdown()


def test_get_project_issues_unknown_repo_returns_404() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        try:
            _get(server, "/api/projects/nosetech/unknown-repo/issues")
            raise AssertionError("expected HTTPError")
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        server.shutdown()


def test_get_project_issues_returns_502_when_gh_fails() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()

    def failing_page(repo: str, **kwargs) -> IssuePage:
        raise subprocess.CalledProcessError(1, "gh")

    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        list_issue_page=failing_page,
    )
    try:
        try:
            _get(server, "/api/projects/nosetech/project-a/issues")
            raise AssertionError("expected HTTPError")
        except urllib.error.HTTPError as e:
            assert e.code == 502
    finally:
        server.shutdown()


def _issue_in(repo: str, number: int, labels: list[str]) -> IssueSummary:
    return IssueSummary(
        repo=repo,
        number=number,
        title="t",
        labels=labels,
        comments=[],
        updated_at="2026-08-01T00:00:00Z",
    )


PROJECT_B = Project(repo="nosetech/project-b", worktree_path="/tmp/project-b")


def test_get_api_state_includes_polling_timestamps_and_hides_internal_issues() -> None:
    store = StateStore()
    store.set(
        AggregatedState(
            project_status=[
                ProjectStatus(repo="nosetech/project-a", fetched_at="2026-10-06T00:00:00+00:00")
            ],
            last_polled_at="2026-10-06T00:00:01+00:00",
            issues_by_repo={"nosetech/project-a": []},
        )
    )
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        _, body = _get(server, "/api/state")
        assert body["last_polled_at"] == "2026-10-06T00:00:01+00:00"
        assert body["project_status"][0]["fetched_at"] == "2026-10-06T00:00:00+00:00"
        assert "issues_by_repo" not in body
    finally:
        server.shutdown()


def test_post_project_refresh_updates_only_that_repo_in_store() -> None:
    store = StateStore()
    store.set(
        AggregatedState(
            project_status=[
                ProjectStatus(repo=PROJECT_A.repo, fetched_at="old-a"),
                ProjectStatus(repo=PROJECT_B.repo, fetched_at="old-b"),
            ],
            last_polled_at="old-poll",
            issues_by_repo={
                PROJECT_A.repo: [],
                PROJECT_B.repo: [_issue_in(PROJECT_B.repo, 9, [STATUS_TODO])],
            },
        )
    )
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A, PROJECT_B],
        dispatch_queue=dispatch_queue,
        list_issues=lambda repo: [_issue_in(repo, 1, [STATUS_IN_REVIEW])],
        list_linked_prs=lambda repo, n: [_pr_candidate(55)],
    )
    try:
        status, body = _post(server, f"/api/projects/{PROJECT_A.repo}/refresh", {})
        assert status == 200
        assert [i["number"] for i in body["issues"]] == [1]
        assert body["fetched_at"] != "old-a"
        by_repo = {p["repo"]: p for p in body["state"]["project_status"]}
        assert by_repo[PROJECT_A.repo]["fetched_at"] == body["fetched_at"]
        assert by_repo[PROJECT_A.repo]["counts"][STATUS_IN_REVIEW] == 1
        assert by_repo[PROJECT_B.repo]["fetched_at"] == "old-b"
        assert by_repo[PROJECT_B.repo]["counts"][STATUS_TODO] == 1
        assert body["state"]["last_polled_at"] == "old-poll"
        assert store.get().reviews[0].pr_number == 55
    finally:
        server.shutdown()


def test_post_project_refresh_returns_404_for_unknown_repo() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, _ = _post(server, "/api/projects/nosetech/unknown/refresh", {})
        assert status == 404
    finally:
        server.shutdown()


def test_post_project_refresh_returns_502_and_keeps_store_when_gh_fails() -> None:
    store = StateStore()
    before = AggregatedState(
        project_status=[ProjectStatus(repo=PROJECT_A.repo, fetched_at="old-a")],
        issues_by_repo={PROJECT_A.repo: []},
    )
    store.set(before)

    def failing(repo: str):
        raise subprocess.CalledProcessError(1, "gh")

    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store, projects=[PROJECT_A], dispatch_queue=dispatch_queue, list_issues=failing
    )
    try:
        status, _ = _post(server, f"/api/projects/{PROJECT_A.repo}/refresh", {})
        assert status == 502
        assert store.get() is before
    finally:
        server.shutdown()


def test_post_project_refresh_works_before_first_poll() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(store, projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, body = _post(server, f"/api/projects/{PROJECT_A.repo}/refresh", {})
        assert status == 200
        assert body["state"]["last_polled_at"] is None
        assert body["state"]["project_status"][0]["fetched_at"] == body["fetched_at"]
    finally:
        server.shutdown()


def test_post_refresh_all_repolls_every_project_and_updates_store() -> None:
    store = StateStore()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A, PROJECT_B],
        dispatch_queue=dispatch_queue,
        list_issues=lambda repo: [_issue_in(repo, 1, [STATUS_TODO])],
    )
    try:
        status, body = _post(server, "/api/refresh", {})
        assert status == 200
        assert body["last_polled_at"] is not None
        assert {p["repo"] for p in body["project_status"]} == {PROJECT_A.repo, PROJECT_B.repo}
        assert all(p["fetched_at"] for p in body["project_status"])
        assert store.get() is not None
    finally:
        server.shutdown()


def test_post_refresh_all_returns_502_and_keeps_store_when_gh_fails() -> None:
    store = StateStore()
    before = AggregatedState()
    store.set(before)

    def failing(repo: str):
        raise subprocess.CalledProcessError(1, "gh")

    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store, projects=[PROJECT_A], dispatch_queue=dispatch_queue, list_issues=failing
    )
    try:
        status, _ = _post(server, "/api/refresh", {})
        assert status == 502
        assert store.get() is before
    finally:
        server.shutdown()


# --- Agent Runnerプロンプト設定API（issue #149） ---


def _put(server, path: str, payload: dict) -> tuple[int, dict]:
    host, port = server.server_address[0], server.server_address[1]
    req = urllib.request.Request(
        f"http://{host}:{port}{path}",
        data=json.dumps(payload).encode("utf-8"),
        method="PUT",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _delete(server, path: str) -> tuple[int, dict]:
    host, port = server.server_address[0], server.server_address[1]
    req = urllib.request.Request(f"http://{host}:{port}{path}", method="DELETE")
    try:
        with urllib.request.urlopen(req) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _prompt_server():
    dispatch_queue, _, _ = _recording_dispatch_queue()
    return _run_server(StateStore(), projects=[PROJECT_A], dispatch_queue=dispatch_queue)[0]


def test_get_prompts_lists_all_prompts_with_required_tokens() -> None:
    server = _prompt_server()
    try:
        status, body = _get(server, "/api/prompts")
    finally:
        server.shutdown()

    assert status == 200
    by_key = {p["key"]: p for p in body["prompts"]}
    assert list(by_key) == [
        "label_instruction",
        "comment_marker_instruction",
        "pr_instruction",
        "final_message_instruction",
        "language_instruction",
        "attachment_instruction",
        "dev_instance_instruction",
        "plan_issue_instruction",
        "approve_default_message",
        "user_name",
    ]
    assert all(p["is_default"] for p in by_key.values())
    comment_tokens = [t["token"] for t in by_key["comment_marker_instruction"]["required_tokens"]]
    assert comment_tokens == ["<!-- producer-desk:bot-comment -->"]


def test_put_prompt_saves_and_marks_as_edited() -> None:
    server = _prompt_server()
    try:
        status, body = _put(server, "/api/prompts/final_message_instruction", {"text": "新本文"})
        _, listed = _get(server, "/api/prompts")
    finally:
        server.shutdown()

    assert status == 200
    assert body["text"] == "新本文"
    assert body["is_default"] is False
    edited = {p["key"]: p for p in listed["prompts"]}["final_message_instruction"]
    assert edited["text"] == "新本文"


def test_put_prompt_missing_required_token_returns_400_with_errors() -> None:
    server = _prompt_server()
    try:
        status, body = _put(server, "/api/prompts/comment_marker_instruction", {"text": "無し"})
    finally:
        server.shutdown()

    assert status == 400
    assert body["errors"] == ["必須トークン <!-- producer-desk:bot-comment --> が含まれていません"]


def test_put_prompt_unknown_placeholder_returns_400() -> None:
    server = _prompt_server()
    try:
        status, body = _put(server, "/api/prompts/final_message_instruction", {"text": "{foo}"})
    finally:
        server.shutdown()

    assert status == 400
    assert "{foo}" in body["error"]


def test_put_prompt_unknown_key_returns_404() -> None:
    server = _prompt_server()
    try:
        status, _ = _put(server, "/api/prompts/nope", {"text": "x"})
    finally:
        server.shutdown()

    assert status == 404


def test_put_prompt_without_text_returns_400() -> None:
    server = _prompt_server()
    try:
        status, _ = _put(server, "/api/prompts/final_message_instruction", {})
    finally:
        server.shutdown()

    assert status == 400


def test_delete_prompt_resets_to_default() -> None:
    server = _prompt_server()
    try:
        _put(server, "/api/prompts/final_message_instruction", {"text": "新本文"})
        status, body = _delete(server, "/api/prompts/final_message_instruction")
    finally:
        server.shutdown()

    assert status == 200
    assert body["is_default"] is True


def test_put_user_name_saves_and_rejects_braces() -> None:
    server = _prompt_server()
    try:
        ok_status, ok_body = _put(server, "/api/prompts/user_name", {"text": "山田さん"})
        bad_status, _ = _put(server, "/api/prompts/user_name", {"text": "{repo}"})
    finally:
        server.shutdown()

    assert ok_status == 200
    assert ok_body["text"] == "山田さん"
    assert ok_body["multiline"] is False
    assert ok_body["placeholders"] == []
    assert bad_status == 400


def _raw_put(server, path: str, body: bytes) -> tuple[int, dict]:
    host, port = server.server_address[0], server.server_address[1]
    req = urllib.request.Request(
        f"http://{host}:{port}{path}",
        data=body,
        method="PUT",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.mark.parametrize("body", [b"[]", b'"text"', b"123", b"null", b"{not json"])
def test_put_prompt_non_object_body_returns_400(body: bytes) -> None:
    server = _prompt_server()
    try:
        status, payload = _raw_put(server, "/api/prompts/final_message_instruction", body)
    finally:
        server.shutdown()

    assert status == 400
    assert "error" in payload


def test_put_prompt_non_string_text_returns_400() -> None:
    server = _prompt_server()
    try:
        status, _ = _put(server, "/api/prompts/final_message_instruction", {"text": 123})
    finally:
        server.shutdown()

    assert status == 400


def test_put_prompt_too_large_returns_413() -> None:
    server = _prompt_server()
    try:
        status, _ = _put(
            server, "/api/prompts/final_message_instruction", {"text": "a" * (300 * 1024)}
        )
    finally:
        server.shutdown()

    assert status == 413


def test_put_prompt_recovers_from_broken_yaml(_isolated_prompts_path) -> None:
    _isolated_prompts_path.write_text("prompts: [unclosed", encoding="utf-8")
    server = _prompt_server()
    try:
        list_status, _ = _get(server, "/api/prompts")
        status, body = _put(server, "/api/prompts/final_message_instruction", {"text": "復旧"})
    finally:
        server.shutdown()

    assert list_status == 200
    assert status == 200
    assert body["text"] == "復旧"


def test_put_prompt_storage_failure_returns_500(_isolated_prompts_path, monkeypatch) -> None:
    def boom(spec, text):  # noqa: ANN001
        raise PromptStorageError("書き込めません")

    monkeypatch.setattr("orchestrator.server.save_prompt_override", boom)
    server = _prompt_server()
    try:
        status, body = _put(server, "/api/prompts/final_message_instruction", {"text": "x"})
    finally:
        server.shutdown()

    assert status == 500
    assert body["error"] == "書き込めません"


def _issue_with_comments(number: int, labels: list[str], bodies: list[str]) -> IssueSummary:
    return IssueSummary(
        repo="nosetech/project-a",
        number=number,
        title="t",
        labels=labels,
        comments=[{"id": f"c{i}", "body": b} for i, b in enumerate(bodies)],
        updated_at="2026-01-01T00:00:00Z",
    )


def test_dispatch_status_and_redispatch_flow() -> None:
    """issue #215: 状態チェックで未処理指示を検知し、コメント再投稿なしで再実行できる。"""
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_NEEDS_HUMAN_DECISION}})
    comments = FakeComments()
    dispatch_queue, calls, event = _recording_dispatch_queue()
    issues = [
        _issue_with_comments(
            1, [STATUS_NEEDS_HUMAN_DECISION], ["Agent Runner実行結果:\nx", "再開して"]
        )
    ]
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_issues=lambda repo: issues,
    )
    try:
        status, body = _get(server, "/api/projects/nosetech/project-a/issues/1/dispatch-status")
        assert status == 200
        assert body["state"] == "not_dispatched"
        assert body["pending_message"] == "再開して"
        assert body["redispatchable"] is True

        status, body = _post(server, "/api/projects/nosetech/project-a/issues/1/redispatch", {})
        assert status == 200
        assert event.wait(timeout=2)
        assert calls == [("nosetech/project-a", 1, "再開して")]
        assert labels.labels_by_issue[1] == {STATUS_IN_PROGRESS}
        assert [c[2] for c in comments.posted] == [":repeat: ダッシュボードから再実行しました"]
    finally:
        server.shutdown()


def test_redispatch_without_pending_instruction_returns_422() -> None:
    store = StateStore()
    labels = FakeLabels(initial={1: {STATUS_TODO}})
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        store,
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=FakeComments().post_comment,
        list_issues=lambda repo: [_issue_with_comments(1, [STATUS_TODO], [])],
    )
    try:
        status, body = _post(server, "/api/projects/nosetech/project-a/issues/1/redispatch", {})
        assert status == 422
    finally:
        server.shutdown()


def test_mark_in_review_transitions_needs_human_decision_without_comment_or_dispatch() -> None:
    """issue #274: 判断待ち→レビュー待ちはラベル変更のみ（コメント・ディスパッチなし）。"""
    labels = FakeLabels(initial={1: {STATUS_NEEDS_HUMAN_DECISION}})
    comments = FakeComments()
    dispatch_queue, calls, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
    )
    try:
        path = "/api/projects/nosetech/project-a/issues/1/mark-in-review"
        status, body = _post(server, path, {})
        assert status == 200
        assert labels.labels_by_issue[1] == {STATUS_IN_REVIEW}
        assert comments.posted == []
        assert calls == []
        # 判断待ちでなくなったため再実行は拒否される
        status, _ = _post(server, path, {})
        assert status == 409
        assert labels.labels_by_issue[1] == {STATUS_IN_REVIEW}
    finally:
        server.shutdown()


def test_mark_in_review_rejects_non_decision_issue_and_unknown_repo() -> None:
    labels = FakeLabels(initial={1: {STATUS_IN_PROGRESS}})
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=FakeComments().post_comment,
    )
    try:
        status, _ = _post(server, "/api/projects/nosetech/project-a/issues/1/mark-in-review", {})
        assert status == 409
        assert labels.labels_by_issue[1] == {STATUS_IN_PROGRESS}
        status, _ = _post(server, "/api/projects/nosetech/unknown/issues/1/mark-in-review", {})
        assert status == 404
    finally:
        server.shutdown()


def _mark_todo_server(labels: FakeLabels, states: dict[int, str] | None = None, **kwargs):
    dispatch_queue, calls, _ = _recording_dispatch_queue()
    comments = FakeComments()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        get_issue_state=lambda repo, n: (states or {}).get(n, "OPEN"),
        post_comment=comments.post_comment,
        **kwargs,
    )
    return server, calls, comments


def test_mark_todo_adds_status_todo_without_comment_or_dispatch() -> None:
    """issue #357: status:todo付与はラベル変更のみ（コメント・ディスパッチなし）。"""
    labels = FakeLabels(initial={1: {"enhancement"}})
    server, calls, comments = _mark_todo_server(labels)
    try:
        path = "/api/projects/nosetech/project-a/issues/1/mark-todo"
        status, body = _post(server, path, {})
        assert status == 200
        assert body == {"label": STATUS_TODO}
        assert labels.labels_by_issue[1] == {"enhancement", STATUS_TODO}
        assert comments.posted == []
        assert calls == []
        # 状態ラベルが付いたため再実行は拒否される
        status, _ = _post(server, path, {})
        assert status == 409
    finally:
        server.shutdown()


@pytest.mark.parametrize(
    ("initial", "state"),
    [
        ({STATUS_IN_PROGRESS}, "OPEN"),
        ({STATUS_CLOSED}, "CLOSED"),
        (set(), "CLOSED"),
        ({INBOX_LABEL, "bug"}, "OPEN"),
    ],
)
def test_mark_todo_rejects_non_untagged_issue(initial: set[str], state: str) -> None:
    labels = FakeLabels(initial={1: set(initial)})
    server, _, _ = _mark_todo_server(labels, {1: state})
    try:
        status, body = _post(server, "/api/projects/nosetech/project-a/issues/1/mark-todo", {})
        assert status == 409
        assert "error" in body
        assert labels.labels_by_issue[1] == initial
    finally:
        server.shutdown()


def test_mark_todo_unknown_repo_returns_404() -> None:
    labels = FakeLabels(initial={1: set()})
    server, _, _ = _mark_todo_server(labels)
    try:
        status, _ = _post(server, "/api/projects/nosetech/unknown/issues/1/mark-todo", {})
        assert status == 404
    finally:
        server.shutdown()


def test_mark_todo_read_only_returns_403() -> None:
    labels = FakeLabels(initial={1: set()})
    server, _, _ = _mark_todo_server(labels, read_only=True)
    try:
        status, _ = _post(server, "/api/projects/nosetech/project-a/issues/1/mark-todo", {})
        assert status == 403
        assert labels.labels_by_issue[1] == set()
    finally:
        server.shutdown()


def test_mark_todo_returns_502_when_gh_fails() -> None:
    labels = FakeLabels(initial={1: set()})

    def failing_add(repo: str, issue_number: int, label: str) -> None:
        raise subprocess.CalledProcessError(1, ["gh"], stderr="boom")

    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=failing_add,
        remove_label=labels.remove_label,
        get_issue_state=lambda repo, n: "OPEN",
    )
    try:
        status, _ = _post(server, "/api/projects/nosetech/project-a/issues/1/mark-todo", {})
        assert status == 502
    finally:
        server.shutdown()


def test_mark_todo_rejects_while_other_operation_in_flight() -> None:
    """同一issueの他操作（instruct等）の処理中は409（InstructInFlightLocks共有）。"""
    labels = FakeLabels(initial={1: set()})
    entered = threading.Event()
    release = threading.Event()

    def blocking_state(repo: str, n: int) -> str:
        entered.set()
        release.wait(5)
        return "OPEN"

    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        get_issue_state=blocking_state,
    )
    path = "/api/projects/nosetech/project-a/issues/1/mark-todo"
    results: list[int] = []
    worker = threading.Thread(target=lambda: results.append(_post(server, path, {})[0]))
    try:
        worker.start()
        assert entered.wait(5)
        status, _ = _post(server, path, {})
        assert status == 409
        release.set()
        worker.join(5)
        assert results == [200]
        assert labels.labels_by_issue[1] == {STATUS_TODO}
    finally:
        release.set()
        server.shutdown()


def test_get_attachment_streams_fetched_body_and_uses_token() -> None:
    from orchestrator.attachments import AttachmentResponse

    calls: list[tuple] = []

    def fake_fetch(url: str, *, token: str | None, range_header: str | None):
        calls.append((url, token, range_header))
        return AttachmentResponse(
            status=200, headers={"Content-Type": "image/png"}, body=io.BytesIO(b"PNGDATA")
        )

    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        github_token="ghp_x",
        fetch_attachment_fn=fake_fetch,
    )
    try:
        host, port = server.server_address[0], server.server_address[1]
        url = "https://github.com/user-attachments/assets/07724aab-a5ec-4183-a942-845fccd103f1"
        quoted = urllib.parse.quote(url, safe="")
        with urllib.request.urlopen(f"http://{host}:{port}/api/attachment?url={quoted}") as r:
            assert r.status == 200
            assert r.headers["Content-Type"] == "image/png"
            assert r.read() == b"PNGDATA"
        assert calls == [(url, "ghp_x", None)]
    finally:
        server.shutdown()


def test_get_attachment_returns_error_status_from_fetch() -> None:
    from orchestrator.attachments import AttachmentError

    def fake_fetch(url: str, *, token: str | None, range_header: str | None):
        raise AttachmentError("not found", status=404)

    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        fetch_attachment_fn=fake_fetch,
    )
    try:
        status, body = _get_allow_error(server, "/api/attachment?url=https%3A%2F%2Fgithub.com%2Fx")
        assert status == 404
        assert body == {"error": "not found"}
    finally:
        server.shutdown()


def test_get_attachment_without_url_returns_400() -> None:
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(StateStore(), projects=[PROJECT_A], dispatch_queue=dispatch_queue)
    try:
        status, _ = _get_allow_error(server, "/api/attachment")
        assert status == 400
    finally:
        server.shutdown()


def test_read_only_server_rejects_write_requests_without_side_effects() -> None:
    labels = FakeLabels({1: {STATUS_TODO}})
    comments = FakeComments()
    creator = FakeIssueCreator()
    dispatch_queue, dispatch_calls, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        create_issue=creator.create_issue,
        read_only=True,
    )
    try:
        repo = PROJECT_A.repo
        results = [
            _post(server, f"/api/projects/{repo}/issues/1/instruct", {"action": "approve"}),
            _post(server, f"/api/projects/{repo}/issues/1/redispatch", {}),
            _post(server, f"/api/projects/{repo}/issues/1/mark-in-review", {}),
            _post(server, f"/api/projects/{repo}/issues/1/limit-wait/cancel", {}),
            _post(server, f"/api/projects/{repo}/issues", {"title": "t", "body": "b"}),
            _patch(server, f"/api/projects/{repo}/settings", {"execution_mode": "claude_code"}),
            _put(server, "/api/prompts/anything", {"body": "x"}),
            _delete(server, "/api/prompts/anything"),
            _post(server, f"/api/projects/{repo}/inbox", {"title": "t", "kind": "bug"}),
            _patch(server, f"/api/projects/{repo}/inbox/1", {"title": "t", "kind": "bug"}),
            _delete(server, f"/api/projects/{repo}/inbox/1"),
        ]
        for status, body in results:
            assert status == 403
            assert "読み取り専用" in body["error"]
        assert labels.labels_by_issue == {1: {STATUS_TODO}}
        assert comments.posted == []
        assert creator.created == []
        assert dispatch_calls == []
    finally:
        server.shutdown()


def test_read_only_server_still_serves_read_apis() -> None:
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(), projects=[PROJECT_A], dispatch_queue=dispatch_queue, read_only=True
    )
    try:
        assert _get(server, "/api/settings")[0] == 200
        assert _post(server, "/api/refresh", {})[0] == 200
    finally:
        server.shutdown()


# issue #288: inbox（バグ・機能アイデアの一行メモ）API。
class FakeInboxGithub:
    def __init__(self) -> None:
        self.updated: list[tuple[str, int, str, str]] = []
        self.closed: list[tuple[str, int]] = []
        self.ensured: list[str] = []

    def update_issue(self, repo: str, number: int, title: str, body: str) -> None:
        self.updated.append((repo, number, title, body))

    def close_not_planned(self, repo: str, number: int) -> None:
        self.closed.append((repo, number))

    def ensure_labels(self, repo: str) -> None:
        self.ensured.append(repo)


def _inbox_server(labels: FakeLabels, creator: FakeIssueCreator, gh: FakeInboxGithub):
    dispatch_queue, calls, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        create_issue=creator.create_issue,
        update_issue=gh.update_issue,
        close_issue_not_planned=gh.close_not_planned,
        ensure_inbox_labels=gh.ensure_labels,
    )
    return server, calls


def test_create_inbox_adds_inbox_and_kind_labels_without_status_or_dispatch() -> None:
    labels, creator, gh = FakeLabels(), FakeIssueCreator(start_number=50), FakeInboxGithub()
    server, calls = _inbox_server(labels, creator, gh)
    try:
        status, body = _post(
            server,
            "/api/projects/nosetech/project-a/inbox",
            {"title": "  明細がずれる ", "body": "再現手順", "kind": "bug"},
        )

        assert status == 201 and body["issue_number"] == 50
        assert creator.created == [("nosetech/project-a", "明細がずれる", "再現手順")]
        assert labels.labels_by_issue[50] == {"inbox", "bug"}
        assert gh.ensured == ["nosetech/project-a"]
        assert calls == []
    finally:
        server.shutdown()


@pytest.mark.parametrize(
    "payload",
    [{"title": "t", "kind": "feature"}, {"title": "  ", "kind": "bug"}, {"kind": "bug"}],
)
def test_create_inbox_rejects_invalid_input(payload: dict) -> None:
    labels, creator, gh = FakeLabels(), FakeIssueCreator(), FakeInboxGithub()
    server, _ = _inbox_server(labels, creator, gh)
    try:
        status, _body = _post(server, "/api/projects/nosetech/project-a/inbox", payload)

        assert status == 400
        assert creator.created == []
    finally:
        server.shutdown()


def test_update_inbox_swaps_kind_label_idempotently() -> None:
    labels = FakeLabels({7: {"inbox", "bug"}})
    gh = FakeInboxGithub()
    server, _ = _inbox_server(labels, FakeIssueCreator(), gh)
    try:
        payload = {"title": "新タイトル", "body": "本文", "kind": "enhancement"}
        for _ in range(2):  # 再実行しても収束する
            status, _body = _patch(server, "/api/projects/nosetech/project-a/inbox/7", payload)
            assert status == 200

        assert labels.labels_by_issue[7] == {"inbox", "enhancement"}
        assert gh.updated[0] == ("nosetech/project-a", 7, "新タイトル", "本文")
    finally:
        server.shutdown()


def test_update_and_delete_inbox_reject_non_inbox_issue() -> None:
    labels = FakeLabels({8: {"status:todo"}})
    gh = FakeInboxGithub()
    server, _ = _inbox_server(labels, FakeIssueCreator(), gh)
    try:
        s1, _ = _patch(
            server, "/api/projects/nosetech/project-a/inbox/8", {"title": "t", "kind": "bug"}
        )
        s2, _ = _delete(server, "/api/projects/nosetech/project-a/inbox/8")

        assert (s1, s2) == (409, 409)
        assert gh.updated == [] and gh.closed == []
    finally:
        server.shutdown()


def test_delete_inbox_closes_as_not_planned() -> None:
    labels = FakeLabels({9: {"inbox", "other"}})
    gh = FakeInboxGithub()
    server, _ = _inbox_server(labels, FakeIssueCreator(), gh)
    try:
        status, _body = _delete(server, "/api/projects/nosetech/project-a/inbox/9")

        assert status == 200
        assert gh.closed == [("nosetech/project-a", 9)]
    finally:
        server.shutdown()


def test_promote_inbox_item_updates_existing_issue_instead_of_creating() -> None:
    labels = FakeLabels({11: {"inbox", "enhancement"}})
    creator, gh = FakeIssueCreator(), FakeInboxGithub()
    server, calls = _inbox_server(labels, creator, gh)
    try:
        status, body = _post(
            server,
            "/api/projects/nosetech/project-a/issues",
            {"title": "計画後", "prompt": "本文", "dispatch": "queued", "issueNumber": 11},
        )

        assert status == 201 and body["issue_number"] == 11 and body["dispatched"] is False
        assert creator.created == []  # 重複issueを作らない
        assert gh.updated == [("nosetech/project-a", 11, "計画後", "本文")]
        # inboxを外してstatus:todoを付与。種別ラベルは残す。
        assert labels.labels_by_issue[11] == {"enhancement", "status:todo"}
        assert calls == []
    finally:
        server.shutdown()


def test_promote_rejects_non_inbox_issue_number() -> None:
    labels = FakeLabels({12: {"status:in-progress"}})
    creator, gh = FakeIssueCreator(), FakeInboxGithub()
    server, _ = _inbox_server(labels, creator, gh)
    try:
        status, _body = _post(
            server,
            "/api/projects/nosetech/project-a/issues",
            {"title": "t", "prompt": "p", "dispatch": "queued", "issueNumber": 12},
        )

        assert status == 400
        assert gh.updated == []
    finally:
        server.shutdown()


class FakeIssueMeta:
    def __init__(self, fail_on: set[int] | None = None) -> None:
        self.calls: list[tuple[int, dict]] = []
        self.fail_on = fail_on or set()

    def update(self, repo: str, number: int, **kwargs) -> None:
        if number in self.fail_on:
            raise subprocess.CalledProcessError(1, ["gh"])
        self.calls.append((number, kwargs))


def _meta_server(meta: FakeIssueMeta, labels: FakeLabels | None = None, **kwargs):
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=_recording_dispatch_queue()[0],
        get_labels=(labels or FakeLabels()).get_labels,
        list_repo_labels=lambda repo: ["bug", "enhancement", "docs"],
        list_open_milestones=lambda repo: ["v1", "v2"],
        update_issue_meta=meta.update,
        **kwargs,
    )
    return server


META_PATH = "/api/projects/nosetech/project-a/issues/meta"


def test_issues_meta_applies_milestone_and_label_diff_only() -> None:
    meta = FakeIssueMeta()
    server = _meta_server(meta, FakeLabels({1: {"bug"}, 2: set()}))
    try:
        status, body = _patch(
            server,
            META_PATH,
            {
                "issues": [1, 2],
                "milestone": {"mode": "set", "value": "v1"},
                "add_labels": ["bug", "docs"],
                "remove_labels": ["enhancement"],
            },
        )
        assert status == 200
        assert body == {"succeeded": [1, 2], "failed": []}
        assert meta.calls[0][1]["add_labels"] == ["docs"]  # 既に付いているbugは追加しない
        assert meta.calls[0][1]["remove_labels"] == []
        assert meta.calls[1][1]["add_labels"] == ["bug", "docs"]
        assert meta.calls[1][1]["milestone"] == "v1"
    finally:
        server.shutdown()


def test_issues_meta_clear_milestone() -> None:
    meta = FakeIssueMeta()
    server = _meta_server(meta)
    try:
        status, _ = _patch(server, META_PATH, {"issues": [3], "milestone": {"mode": "clear"}})
        assert status == 200
        assert meta.calls[0][1]["clear_milestone"] is True
        assert meta.calls[0][1]["milestone"] is None
    finally:
        server.shutdown()


@pytest.mark.parametrize(
    "payload",
    [
        {"issues": [1], "add_labels": ["status:todo"]},
        {"issues": [1], "remove_labels": ["needs-human-decision"]},
        {"issues": [1], "add_labels": ["nothing-like-this"]},
        {"issues": [1], "milestone": {"mode": "set", "value": "v9"}},
        {"issues": [1], "milestone": {"mode": "set"}},
        {"issues": [1], "add_labels": ["bug"], "remove_labels": ["bug"]},
        {"issues": [], "add_labels": ["bug"]},
        {"issues": list(range(1, 102)), "add_labels": ["bug"]},
        {"issues": [1]},
    ],
)
def test_issues_meta_rejects_invalid_requests_without_writing(payload: dict) -> None:
    meta = FakeIssueMeta()
    server = _meta_server(meta)
    try:
        status, _ = _patch(server, META_PATH, payload)
        assert status == 400
        assert meta.calls == []
    finally:
        server.shutdown()


def test_issues_meta_reports_partial_failure() -> None:
    meta = FakeIssueMeta(fail_on={2})
    server = _meta_server(meta)
    try:
        status, body = _patch(server, META_PATH, {"issues": [1, 2, 3], "add_labels": ["bug"]})
        assert status == 200
        assert body["succeeded"] == [1, 3]
        assert [f["number"] for f in body["failed"]] == [2]
    finally:
        server.shutdown()


def test_issues_meta_unknown_repo_is_404() -> None:
    server = _meta_server(FakeIssueMeta())
    try:
        status, _ = _patch(
            server,
            "/api/projects/nosetech/other/issues/meta",
            {"issues": [1], "add_labels": ["bug"]},
        )
        assert status == 404
    finally:
        server.shutdown()


def test_issues_meta_is_rejected_in_read_only_mode() -> None:
    meta = FakeIssueMeta()
    server = _meta_server(meta, read_only=True)
    try:
        status, _ = _patch(server, META_PATH, {"issues": [1], "add_labels": ["bug"]})
        assert status == 403
        assert meta.calls == []
    finally:
        server.shutdown()


def test_list_issues_includes_repo_labels_or_null_on_failure() -> None:
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=_recording_dispatch_queue()[0],
        list_repo_labels=lambda repo: ["bug"],
    )
    try:
        _, body = _get(server, "/api/projects/nosetech/project-a/issues")
        assert body["labels"] == ["bug"]
    finally:
        server.shutdown()

    def boom(repo: str) -> list[str]:
        raise subprocess.CalledProcessError(1, ["gh"])

    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=_recording_dispatch_queue()[0],
        list_repo_labels=boom,
    )
    try:
        _, body = _get(server, "/api/projects/nosetech/project-a/issues")
        assert body["labels"] is None
    finally:
        server.shutdown()


# --- 定型文（issue #323） ---


def test_snippets_crud_and_reorder() -> None:
    server = _prompt_server()
    try:
        empty_status, empty = _get(server, "/api/snippets")
        s1, a = _request(server, "POST", "/api/snippets", {"title": "A", "body": "本文A"})
        _, b = _request(server, "POST", "/api/snippets", {"title": "B", "body": "本文B"})
        s2, updated = _request(
            server, "PUT", f"/api/snippets/{a['id']}", {"title": "A2", "body": "x"}
        )
        s3, ordered = _request(server, "PUT", "/api/snippets/order", {"ids": [b["id"], a["id"]]})
        s4, after_delete = _request(server, "DELETE", f"/api/snippets/{b['id']}")
        _, listed = _get(server, "/api/snippets")
    finally:
        server.shutdown()

    assert (empty_status, empty) == (200, {"snippets": []})
    assert s1 == 201 and a["title"] == "A"
    assert s2 == 200 and updated == {"id": a["id"], "title": "A2", "body": "x"}
    assert s3 == 200 and [s["id"] for s in ordered["snippets"]] == [b["id"], a["id"]]
    assert s4 == 200 and after_delete["snippets"] == [updated]
    assert listed["snippets"] == [updated]


def test_snippet_validation_and_not_found_errors() -> None:
    server = _prompt_server()
    try:
        invalid = _request(server, "POST", "/api/snippets", {"title": "", "body": ""})
        missing_put = _request(server, "PUT", "/api/snippets/abc123", {"title": "t", "body": "b"})
        missing_delete = _request(server, "DELETE", "/api/snippets/abc123")
        stale_order = _request(server, "PUT", "/api/snippets/order", {"ids": ["abc123"]})
        not_object = _request(server, "POST", "/api/snippets", [])  # type: ignore[arg-type]
        bad_ids = _request(server, "PUT", "/api/snippets/order", {"ids": "x"})
    finally:
        server.shutdown()

    assert invalid[0] == 400
    assert "タイトルが空です" in invalid[1]["errors"]
    assert missing_put[0] == 404
    assert missing_delete[0] == 404
    assert stale_order[0] == 409
    assert not_object[0] == 400
    assert bad_ids[0] == 400


def test_get_snippets_returns_empty_for_broken_yaml(_isolated_snippets_path) -> None:
    _isolated_snippets_path.write_text("snippets: [unclosed", encoding="utf-8")
    server = _prompt_server()
    try:
        status, body = _get(server, "/api/snippets")
    finally:
        server.shutdown()

    assert (status, body) == (200, {"snippets": []})


def test_snippet_writes_rejected_in_read_only_mode(_isolated_snippets_path) -> None:
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(), projects=[PROJECT_A], dispatch_queue=dispatch_queue, read_only=True
    )
    try:
        results = [
            _request(server, "POST", "/api/snippets", {"title": "t", "body": "b"}),
            _request(server, "PUT", "/api/snippets/abc123", {"title": "t", "body": "b"}),
            _request(server, "PUT", "/api/snippets/order", {"ids": []}),
            _request(server, "DELETE", "/api/snippets/abc123"),
        ]
        list_status, _ = _get(server, "/api/snippets")
    finally:
        server.shutdown()

    assert [status for status, _ in results] == [403, 403, 403, 403]
    assert list_status == 200
    assert not _isolated_snippets_path.exists()


def _limit_wait_issue(*, latest_body: str, labels: list[str] | None = None) -> IssueSummary:
    return IssueSummary(
        repo=PROJECT_A.repo,
        number=1,
        title="t",
        labels=labels if labels is not None else [STATUS_NEEDS_HUMAN_DECISION],
        comments=[{"body": latest_body}],
        updated_at="2026-11-27T00:00:00Z",
    )


_LIMIT_WAIT_BODY = (
    ":warning: 利用リミット\n\n<!-- producer-desk:limit-wait\n"
    '{"reset_at": "2026-11-27T13:00:00+09:00", "attempt": 1}\n-->\n\n'
    "<!-- producer-desk:bot-comment -->"
)


def test_cancel_limit_wait_posts_cancel_comment_without_label_change() -> None:
    """issue #331: 自動再開の取り消しは取り消しコメントの投稿のみ（ラベル・ディスパッチなし）。"""
    labels = FakeLabels(initial={1: {STATUS_NEEDS_HUMAN_DECISION}})
    comments = FakeComments()
    dispatch_queue, calls, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        post_comment=comments.post_comment,
        list_issues=lambda repo: [_limit_wait_issue(latest_body=_LIMIT_WAIT_BODY)],
    )
    try:
        path = "/api/projects/nosetech/project-a/issues/1/limit-wait/cancel"
        status, body = _post(server, path, {})
        assert status == 200
        assert body == {"cancelled": True}
        assert len(comments.posted) == 1
        assert "<!-- producer-desk:limit-wait-cancel -->" in comments.posted[0][2]
        assert labels.labels_by_issue[1] == {STATUS_NEEDS_HUMAN_DECISION}
        assert calls == []
    finally:
        server.shutdown()


def test_cancel_limit_wait_rejects_issue_not_waiting_and_unknown_repo() -> None:
    comments = FakeComments()
    dispatch_queue, _, _ = _recording_dispatch_queue()
    server, _ = _run_server(
        StateStore(),
        projects=[PROJECT_A],
        dispatch_queue=dispatch_queue,
        post_comment=comments.post_comment,
        list_issues=lambda repo: [
            _limit_wait_issue(latest_body="人間の返信")  # マーカーの後に返信済み
        ],
    )
    try:
        status, _ = _post(server, "/api/projects/nosetech/project-a/issues/1/limit-wait/cancel", {})
        assert status == 409
        assert comments.posted == []
        status, _ = _post(server, "/api/projects/nosetech/unknown/issues/1/limit-wait/cancel", {})
        assert status == 404
    finally:
        server.shutdown()
