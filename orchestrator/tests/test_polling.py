"""orchestrator.polling の単体テスト。gh呼び出し・待機はフェイクに差し替える。"""

from __future__ import annotations

import logging
import subprocess
import threading

from orchestrator.aggregation import IssueSummary, PrCandidate
from orchestrator.config import Project
from orchestrator.labels import (
    STATUS_IN_PROGRESS,
    STATUS_IN_REVIEW,
    STATUS_NEEDS_HUMAN_DECISION,
    STATUS_TODO,
)
from orchestrator.polling import fetch_project_issues, poll_once, run_polling_loop

PROJECT_A = Project(repo="nosetech/project-a", worktree_path="/tmp/project-a")
PROJECT_B = Project(repo="nosetech/project-b", worktree_path="/tmp/project-b")


def _issue(repo: str, number: int, labels: list[str]) -> IssueSummary:
    return IssueSummary(
        repo=repo,
        number=number,
        title="t",
        labels=labels,
        comments=[],
        updated_at="2026-08-01T00:00:00Z",
    )


def test_poll_once_fetches_each_project_and_aggregates() -> None:
    fixtures = {
        "nosetech/project-a": [_issue("nosetech/project-a", 1, [STATUS_NEEDS_HUMAN_DECISION])],
        "nosetech/project-b": [],
    }

    def list_issues(repo: str) -> list[IssueSummary]:
        return fixtures[repo]

    state = poll_once(
        [PROJECT_A, PROJECT_B], list_issues=list_issues, list_linked_prs=lambda repo, n: []
    )

    assert [(i.repo, i.number) for i in state.decisions] == [("nosetech/project-a", 1)]


def test_poll_once_resolves_pr_number_only_for_in_review_and_decision_issues() -> None:
    fixtures = {
        "nosetech/project-a": [
            _issue("nosetech/project-a", 1, [STATUS_IN_REVIEW]),
            _issue("nosetech/project-a", 2, [STATUS_NEEDS_HUMAN_DECISION]),
            _issue("nosetech/project-a", 3, [STATUS_IN_PROGRESS]),
            _issue("nosetech/project-a", 4, [STATUS_TODO]),
        ],
    }
    resolved_calls: list[tuple[str, int]] = []

    def list_issues(repo: str) -> list[IssueSummary]:
        return fixtures[repo]

    def list_linked_prs(repo: str, issue_number: int) -> list[PrCandidate]:
        resolved_calls.append((repo, issue_number))
        return [PrCandidate(number=33, title="PR", url="u")]

    state = poll_once([PROJECT_A], list_issues=list_issues, list_linked_prs=list_linked_prs)

    assert resolved_calls == [("nosetech/project-a", 1), ("nosetech/project-a", 2)]
    assert state.reviews[0].pr_number == 33
    assert state.decisions[0].pr_number == 33


def test_poll_once_reflects_label_transition_made_by_on_issues_fetched() -> None:
    """issue #97: on_issues_fetched内でオーケストレータ自身が行ったラベル遷移
    （コメント指示検知・クローズ検知を模したフェイク）が、同一poll_once呼び出しの
    aggregate()結果（プロジェクト状況）に反映されることを検証する。"""
    state_by_repo = {
        "nosetech/project-a": [_issue("nosetech/project-a", 1, [STATUS_TODO])],
    }

    def list_issues(repo: str) -> list[IssueSummary]:
        # 呼び出すたびに現在の状態ラベルを反映した最新のイシュー一覧を返す
        # （実際のgh CLI呼び出しと同様、都度GitHubから取得し直す想定）
        return [
            _issue(issue.repo, issue.number, list(issue.labels)) for issue in state_by_repo[repo]
        ]

    def on_issues_fetched(issues_by_repo: dict[str, list[IssueSummary]]) -> None:
        # コメント指示検知等によりオーケストレータ自身がラベルを書き換える処理を模す
        state_by_repo["nosetech/project-a"][0].labels = [STATUS_IN_PROGRESS]

    state = poll_once(
        [PROJECT_A],
        list_issues=list_issues,
        on_issues_fetched=on_issues_fetched,
    )

    assert [p.label for p in state.project_status] == [STATUS_IN_PROGRESS]


def test_poll_once_skips_refetch_when_on_issues_fetched_is_none() -> None:
    """`on_issues_fetched`が`None`の場合（`server._refresh_store`からの呼び出し等）は
    再取得せず、無駄なGitHub API呼び出しを避ける（issue #97）。"""
    call_count = 0

    def list_issues(repo: str) -> list[IssueSummary]:
        nonlocal call_count
        call_count += 1
        return []

    poll_once([PROJECT_A], list_issues=list_issues)

    assert call_count == 1


def test_run_polling_loop_calls_on_update_each_cycle_until_stopped() -> None:
    call_count = 0
    updates: list[int] = []
    stop_event = threading.Event()

    def list_issues(repo: str) -> list[IssueSummary]:
        return []

    def on_update(state: object) -> None:
        nonlocal call_count
        call_count += 1
        updates.append(call_count)
        if call_count >= 3:
            stop_event.set()

    run_polling_loop(
        [PROJECT_A],
        interval_seconds=0,
        on_update=on_update,
        list_issues=list_issues,
        stop_event=stop_event,
    )

    assert updates == [1, 2, 3]


def test_run_polling_loop_continues_after_exception() -> None:
    calls = 0
    updates: list[int] = []
    stop_event = threading.Event()

    def list_issues(repo: str) -> list[IssueSummary]:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise RuntimeError("gh issue list failed")
        return []

    def on_update(state: object) -> None:
        updates.append(calls)
        stop_event.set()

    run_polling_loop(
        [PROJECT_A],
        interval_seconds=0,
        on_update=on_update,
        list_issues=list_issues,
        stop_event=stop_event,
    )

    assert calls == 3
    assert updates == [3]


def test_run_polling_loop_continues_after_on_update_exception() -> None:
    updates: list[int] = []
    stop_event = threading.Event()

    def on_update(state: object) -> None:
        updates.append(1)
        if len(updates) == 1:
            raise RuntimeError("boom")
        stop_event.set()

    run_polling_loop(
        [PROJECT_A],
        interval_seconds=0,
        on_update=on_update,
        list_issues=lambda repo: [],
        stop_event=stop_event,
    )

    assert updates == [1, 1]


def test_run_polling_loop_stops_immediately_when_stop_event_already_set() -> None:
    updates: list[int] = []
    stop_event = threading.Event()
    stop_event.set()

    def list_issues(repo: str) -> list[IssueSummary]:
        return []

    def on_update(state: object) -> None:
        updates.append(1)

    run_polling_loop(
        [PROJECT_A],
        interval_seconds=0,
        on_update=on_update,
        list_issues=list_issues,
        stop_event=stop_event,
    )

    # stop_eventが既にセット済みでも、最初の1回は実行してから停止する
    assert updates == [1]


def test_fetch_project_issues_resolves_pr_number_only_for_in_review_and_decision() -> None:
    issues = [
        _issue("nosetech/project-a", 1, [STATUS_IN_REVIEW]),
        _issue("nosetech/project-a", 2, [STATUS_TODO]),
        _issue("nosetech/project-a", 3, [STATUS_NEEDS_HUMAN_DECISION]),
        _issue("nosetech/project-a", 4, [STATUS_IN_PROGRESS]),
    ]

    result = fetch_project_issues(
        PROJECT_A,
        list_issues=lambda repo: issues,
        list_linked_prs=lambda repo, n: [PrCandidate(number=100 + n, title="PR", url="u")],
    )

    assert [(i.number, i.pr_number) for i in result] == [(1, 101), (2, None), (3, 103), (4, None)]


def test_poll_once_records_fetch_and_poll_timestamps() -> None:
    state = poll_once([PROJECT_A, PROJECT_B], list_issues=lambda repo: [])

    assert state.last_polled_at is not None
    assert [p.fetched_at is not None for p in state.project_status] == [True, True]


def test_poll_once_leaves_pr_number_unset_when_candidates_are_ambiguous() -> None:
    """issue #206: 対応PR候補が複数（または0件）なら`pr_number`は特定せず候補のみ保持する。"""
    fixtures = {
        "nosetech/project-a": [
            _issue("nosetech/project-a", 1, [STATUS_IN_REVIEW]),
            _issue("nosetech/project-a", 2, [STATUS_IN_REVIEW]),
        ],
    }
    candidates = {
        1: [PrCandidate(number=33, title="a", url="u"), PrCandidate(number=40, title="b", url="u")],
        2: [],
    }

    state = poll_once(
        [PROJECT_A],
        list_issues=lambda repo: fixtures[repo],
        list_linked_prs=lambda repo, n: candidates[n],
    )

    by_number = {i.number: i for i in state.reviews}
    assert by_number[1].pr_number is None
    assert [c.number for c in by_number[1].pr_candidates] == [33, 40]
    assert by_number[2].pr_number is None
    assert by_number[2].pr_candidates == []


def test_poll_once_decision_without_pr_keeps_pr_unset() -> None:
    """issue #270: 判断待ちでPR未作成（候補0件）でもエラーにならず未設定のまま。"""
    fixtures = {
        "nosetech/project-a": [_issue("nosetech/project-a", 1, [STATUS_NEEDS_HUMAN_DECISION])]
    }

    state = poll_once(
        [PROJECT_A],
        list_issues=lambda repo: fixtures[repo],
        list_linked_prs=lambda repo, n: [],
    )

    assert state.decisions[0].pr_number is None
    assert state.decisions[0].pr_candidates == []


def test_run_polling_loop_logs_stderr_of_failed_gh_command(caplog) -> None:
    """ghの失敗時に`returncode`・`stderr`をログへ出し、ループは継続する（issue #354）。"""
    calls: list[int] = []
    stop_event = threading.Event()

    def list_issues(repo: str) -> list[IssueSummary]:
        calls.append(1)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(
                1, ["gh", "issue", "list"], stderr="HTTP 502: Bad Gateway"
            )
        stop_event.set()
        return []

    with caplog.at_level(logging.ERROR, logger="orchestrator.polling"):
        run_polling_loop(
            [PROJECT_A],
            interval_seconds=0,
            on_update=lambda state: None,
            list_issues=list_issues,
            stop_event=stop_event,
        )

    assert len(calls) == 2
    messages = [r.getMessage() for r in caplog.records]
    assert any("ポーリング周期でエラーが発生しました（連続失敗 1 回）" in m for m in messages)
    detail = [m for m in messages if "外部コマンドの失敗詳細" in m]
    assert len(detail) == 1
    assert "returncode: 1" in detail[0]
    assert "stderr: HTTP 502: Bad Gateway" in detail[0]
