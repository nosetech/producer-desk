"""orchestrator.github_client の単体テスト。gh CLI呼び出しはフェイクに差し替える。"""

from __future__ import annotations

import json
import subprocess

import pytest

from orchestrator.aggregation import IssueSummary, PrCandidate
from orchestrator.github_client import (
    BOT_COMMENT_MARKER,
    close_issue,
    close_issue_not_planned,
    delete_branch,
    ensure_labels,
    get_issue_detail,
    get_issue_state,
    get_pr_branch,
    get_pr_status_check_rollup,
    is_transient_gh_error,
    issue_filter_query,
    list_issue_page,
    list_issues,
    list_linked_prs,
    list_open_milestones,
    list_repo_labels,
    merge_pr,
    post_comment,
    resolve_pr_number,
    update_issue,
    update_issue_meta,
)


def _fake_run(stdout_issues: list[dict]) -> object:
    calls: list[list[str]] = []

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=json.dumps(stdout_issues), stderr=""
        )

    run.calls = calls  # type: ignore[attr-defined]
    return run


def _fake_run_raw(stdout: object) -> object:
    calls: list[list[str]] = []

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=json.dumps(stdout), stderr=""
        )

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_list_issues_parses_gh_output_into_issue_summaries() -> None:
    fake_run = _fake_run(
        [
            {
                "number": 12,
                "title": "ログイン機能のAPI設計について",
                "labels": [{"name": "needs-human-decision"}],
                "comments": [{"body": "承認します。"}],
                "updatedAt": "2026-08-03T05:27:16Z",
                "state": "OPEN",
            }
        ]
    )

    result = list_issues("nosetech/project-a", run=fake_run)

    assert result == [
        IssueSummary(
            repo="nosetech/project-a",
            number=12,
            title="ログイン機能のAPI設計について",
            labels=["needs-human-decision"],
            comments=[{"body": "承認します。"}],
            updated_at="2026-08-03T05:27:16Z",
            state="OPEN",
        )
    ]


def test_list_issues_parses_milestone_title() -> None:
    fake_run = _fake_run(
        [
            {
                "number": 1,
                "title": "a",
                "labels": [],
                "comments": [],
                "updatedAt": "2026-08-03T05:27:16Z",
                "state": "OPEN",
                "milestone": {"number": 3, "title": "v1.0"},
            },
            {
                "number": 2,
                "title": "b",
                "labels": [],
                "comments": [],
                "updatedAt": "2026-08-03T05:27:16Z",
                "state": "OPEN",
                "milestone": None,
            },
        ]
    )

    result = list_issues("nosetech/project-a", run=fake_run)

    assert [i.milestone for i in result] == ["v1.0", None]


def test_list_issues_requests_milestone_field() -> None:
    fake_run = _fake_run([])

    list_issues("nosetech/project-a", run=fake_run)

    assert "milestone" in fake_run.calls[0][fake_run.calls[0].index("--json") + 1].split(",")


def test_list_issues_parses_closed_state() -> None:
    fake_run = _fake_run(
        [
            {
                "number": 5,
                "title": "完了したタスク",
                "labels": [{"name": "status:closed"}],
                "comments": [],
                "updatedAt": "2026-08-04T00:00:00Z",
                "state": "CLOSED",
            }
        ]
    )

    result = list_issues("nosetech/project-a", run=fake_run)

    assert result[0].state == "CLOSED"


def test_list_issues_fetches_all_open_and_recent_closed() -> None:
    fake_run = _fake_run([])

    list_issues("nosetech/project-a", run=fake_run)

    fields = "number,title,labels,comments,updatedAt,state,body,createdAt,milestone"
    base = ["gh", "issue", "list", "--repo", "nosetech/project-a"]
    assert fake_run.calls == [  # type: ignore[attr-defined]
        [*base, "--state", "open", "--json", fields, "--limit", "1000"],
        [*base, "--state", "closed", "--json", fields, "--limit", "50"],
    ]


def test_list_issues_uses_configured_closed_limit() -> None:
    fake_run = _fake_run([])

    list_issues("nosetech/project-a", run=fake_run, closed_limit=20)

    closed_cmd = fake_run.calls[1]  # type: ignore[attr-defined]
    assert closed_cmd[closed_cmd.index("--limit") + 1] == "20"


def _raw_issue(number: int, state: str = "OPEN") -> dict:
    return {
        "number": number,
        "title": f"t{number}",
        "labels": [],
        "comments": [],
        "updatedAt": "2026-08-03T05:27:16Z",
        "state": state,
    }


def _fake_run_by_state(by_state: dict[str, object]) -> object:
    """`--state`の値ごとに応答（issue配列、または送出する例外）を返すフェイク。"""
    calls: list[list[str]] = []

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        response = by_state[cmd[cmd.index("--state") + 1]]
        if isinstance(response, Exception):
            raise response
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=json.dumps(response), stderr=""
        )

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_list_issues_merges_open_and_closed_without_duplicates() -> None:
    # 取得の合間にクローズされたissueは両方に現れうる。先に取得したOpen側を採用する。
    fake_run = _fake_run_by_state(
        {
            "open": [_raw_issue(3), _raw_issue(2)],
            "closed": [_raw_issue(2, "CLOSED"), _raw_issue(1, "CLOSED")],
        }
    )

    result = list_issues("nosetech/project-a", run=fake_run)

    assert [(i.number, i.state) for i in result] == [(3, "OPEN"), (2, "OPEN"), (1, "CLOSED")]


def test_list_issues_propagates_failure_without_partial_result() -> None:
    fake_run = _fake_run_by_state(
        {"open": [_raw_issue(1)], "closed": subprocess.CalledProcessError(1, "gh")}
    )

    try:
        list_issues("nosetech/project-a", run=fake_run)
        raise AssertionError("expected CalledProcessError")
    except subprocess.CalledProcessError:
        pass


def test_list_issues_warns_when_open_limit_reached(caplog) -> None:  # type: ignore[no-untyped-def]
    from orchestrator import github_client

    fake_run = _fake_run_by_state({"open": [_raw_issue(n) for n in range(1, 4)], "closed": []})
    original = github_client.POLL_OPEN_ISSUE_LIMIT
    github_client.POLL_OPEN_ISSUE_LIMIT = 3
    try:
        with caplog.at_level("WARNING", logger="orchestrator.github_client"):
            result = list_issues("nosetech/project-a", run=fake_run)
    finally:
        github_client.POLL_OPEN_ISSUE_LIMIT = original

    assert len(result) == 3
    assert "取得上限" in caplog.text


def test_list_issues_returns_empty_list_when_no_issues() -> None:
    fake_run = _fake_run([])

    assert list_issues("nosetech/project-a", run=fake_run) == []


def test_post_comment_appends_bot_marker() -> None:
    fake_run = _fake_run([])

    post_comment("nosetech/project-a", 12, "Agent Runner実行結果:\n完了しました", run=fake_run)

    [cmd] = fake_run.calls  # type: ignore[attr-defined]
    assert cmd[:4] == ["gh", "api", "repos/nosetech/project-a/issues/12/comments", "-f"]
    posted_body = cmd[4].removeprefix("body=")
    assert posted_body.startswith("Agent Runner実行結果:\n完了しました")
    assert BOT_COMMENT_MARKER in posted_body


def _pr(number: int, *, body: str = "", closing: list[int] | None = None, **extra: object) -> dict:
    return {
        "number": number,
        "title": f"PR {number}",
        "url": f"https://github.com/nosetech/project-a/pull/{number}",
        "isDraft": False,
        "headRefName": f"feature/{number}",
        "baseRefName": "develop",
        "body": body,
        "closingIssuesReferences": [{"number": n} for n in (closing or [])],
        **extra,
    }


def test_list_linked_prs_calls_gh_pr_list_for_open_prs() -> None:
    fake_run = _fake_run_raw([])

    assert list_linked_prs("nosetech/project-a", 30, run=fake_run) == []
    [cmd] = fake_run.calls  # type: ignore[attr-defined]
    assert cmd == [
        "gh",
        "pr",
        "list",
        "--repo",
        "nosetech/project-a",
        "--state",
        "open",
        "--json",
        "number,title,url,isDraft,headRefName,baseRefName,body,closingIssuesReferences",
        "--limit",
        "100",
    ]


def test_list_linked_prs_selects_closing_pr_over_mention_only_pr() -> None:
    """issue #206: `Closes #N`のPRは対応PR、言及だけのPRは候補にしない。"""
    fake_run = _fake_run_raw(
        [
            _pr(40, body="#30 の後続の修正です（言及のみ）"),
            _pr(33, body="対応しました\n\nCloses #30"),
        ]
    )

    candidates = list_linked_prs("nosetech/project-a", 30, run=fake_run)

    assert [c.number for c in candidates] == [33]
    assert candidates[0] == PrCandidate(
        number=33,
        title="PR 33",
        url="https://github.com/nosetech/project-a/pull/33",
        is_draft=False,
        head_ref_name="feature/33",
        base_ref_name="develop",
    )


def test_list_linked_prs_uses_closing_issues_references() -> None:
    fake_run = _fake_run_raw([_pr(33, closing=[30]), _pr(34, closing=[31])])

    candidates = list_linked_prs("nosetech/project-a", 30, run=fake_run)

    assert [c.number for c in candidates] == [33]


def test_list_linked_prs_matches_closing_keyword_followed_by_cjk() -> None:
    """issue #82: `#77で`のようにCJK文字が直後に続いても本文検索で検出できる。"""
    fake_run = _fake_run_raw([_pr(81, body="Closes #77で報告された不具合の修正")])

    assert [c.number for c in list_linked_prs("nosetech/project-a", 77, run=fake_run)] == [81]


def test_list_linked_prs_avoids_matching_longer_issue_numbers() -> None:
    fake_run = _fake_run_raw([_pr(90, body="Closes #770")])

    assert list_linked_prs("nosetech/project-a", 77, run=fake_run) == []


def test_list_linked_prs_returns_all_closing_prs_when_multiple() -> None:
    fake_run = _fake_run_raw([_pr(85, body="Fixes #77"), _pr(81, body="closes #77")])

    candidates = list_linked_prs("nosetech/project-a", 77, run=fake_run)

    assert [c.number for c in candidates] == [85, 81]


def test_resolve_pr_number_returns_number_only_when_unique() -> None:
    assert (
        resolve_pr_number("nosetech/project-a", 30, run=_fake_run_raw([_pr(33, body="Closes #30")]))
        == 33
    )
    ambiguous = _fake_run_raw([_pr(33, body="Closes #30"), _pr(40, body="Closes #30")])
    assert resolve_pr_number("nosetech/project-a", 30, run=ambiguous) is None
    assert resolve_pr_number("nosetech/project-a", 30, run=_fake_run_raw([])) is None


def test_merge_pr_calls_gh_pr_merge_squash() -> None:
    fake_run = _fake_run_raw({})

    merge_pr("nosetech/project-a", 33, run=fake_run)

    [cmd] = fake_run.calls  # type: ignore[attr-defined]
    assert cmd == ["gh", "pr", "merge", "--squash", "--repo", "nosetech/project-a", "33"]


def test_close_issue_calls_gh_issue_close() -> None:
    fake_run = _fake_run_raw({})

    close_issue("nosetech/project-a", 58, run=fake_run)

    [cmd] = fake_run.calls  # type: ignore[attr-defined]
    assert cmd == ["gh", "issue", "close", "--repo", "nosetech/project-a", "58"]


def test_get_pr_branch_returns_head_ref() -> None:
    fake_run = _fake_run_raw({"head": {"ref": "feature/issue-72-delete-branch"}})

    result = get_pr_branch("nosetech/project-a", 33, run=fake_run)

    assert result == "feature/issue-72-delete-branch"
    [cmd] = fake_run.calls  # type: ignore[attr-defined]
    assert cmd == ["gh", "api", "repos/nosetech/project-a/pulls/33"]


def test_get_pr_status_check_rollup_returns_rollup_list() -> None:
    """issue #173: orchestrator.ci_watcherがCI完了判定に使う取得関数。"""
    fake_run = _fake_run_raw(
        {"statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]}
    )

    result = get_pr_status_check_rollup("nosetech/project-a", 172, run=fake_run)

    assert result == [{"status": "COMPLETED", "conclusion": "SUCCESS"}]
    [cmd] = fake_run.calls  # type: ignore[attr-defined]
    assert cmd == [
        "gh",
        "pr",
        "view",
        "172",
        "--repo",
        "nosetech/project-a",
        "--json",
        "statusCheckRollup",
    ]


def test_get_pr_status_check_rollup_returns_empty_list_when_no_checks_configured() -> None:
    fake_run = _fake_run_raw({"statusCheckRollup": None})

    result = get_pr_status_check_rollup("nosetech/project-a", 172, run=fake_run)

    assert result == []


def test_delete_branch_calls_gh_api_delete_ref() -> None:
    fake_run = _fake_run_raw({})

    delete_branch("nosetech/project-a", "feature/issue-72-delete-branch", run=fake_run)

    [cmd] = fake_run.calls  # type: ignore[attr-defined]
    assert cmd == [
        "gh",
        "api",
        "-X",
        "DELETE",
        "repos/nosetech/project-a/git/refs/heads/feature/issue-72-delete-branch",
    ]


def _version_run(stdout: str):
    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")

    return run


def test_gh_supports_attach_by_version() -> None:
    from orchestrator.github_client import gh_supports_attach

    assert gh_supports_attach(run=_version_run("gh version 2.102.0 (2026-01-01)\n")) is True
    assert gh_supports_attach(run=_version_run("gh version 2.99.0 (2026-01-01)\n")) is True
    assert gh_supports_attach(run=_version_run("gh version 2.98.9 (2026-01-01)\n")) is False
    assert gh_supports_attach(run=_version_run("unexpected")) is None


def test_gh_supports_attach_returns_none_when_gh_missing() -> None:
    from orchestrator.github_client import gh_supports_attach

    def run(cmd, **kwargs):
        raise FileNotFoundError

    assert gh_supports_attach(run=run) is None


def test_get_issue_detail_returns_body_and_comments() -> None:
    run = _fake_run_raw(
        {
            "body": "本文",
            "author": {"login": "nosetech"},
            "createdAt": "2026-10-01T00:00:00Z",
            "url": "https://github.com/nosetech/project-a/issues/3",
            "comments": [{"body": "c1", "createdAt": "t", "author": {"login": "a"}, "url": "u"}],
        }
    )

    detail = get_issue_detail("nosetech/project-a", 3, run=run)

    assert detail == {
        "repo": "nosetech/project-a",
        "number": 3,
        "body": "本文",
        "author": {"login": "nosetech"},
        "created_at": "2026-10-01T00:00:00Z",
        "url": "https://github.com/nosetech/project-a/issues/3",
        "comments": [{"body": "c1", "createdAt": "t", "author": {"login": "a"}, "url": "u"}],
    }
    cmd = run.calls[0]
    assert cmd[:3] == ["gh", "issue", "view"]
    assert "3" in cmd and "--repo" in cmd and "nosetech/project-a" in cmd


def test_get_issue_detail_treats_null_body_as_empty() -> None:
    run = _fake_run_raw({"body": None, "comments": []})

    detail = get_issue_detail("nosetech/project-a", 3, run=run)

    assert detail["body"] == ""
    assert detail["comments"] == []


# issue #288: inbox向けのGitHub操作。
def test_update_issue_patches_title_and_body() -> None:
    fake_run = _fake_run({})

    update_issue("nosetech/project-a", 5, "題", "本文", run=fake_run)

    [cmd] = fake_run.calls  # type: ignore[attr-defined]
    assert cmd == [
        "gh",
        "api",
        "-X",
        "PATCH",
        "repos/nosetech/project-a/issues/5",
        "-f",
        "title=題",
        "-f",
        "body=本文",
    ]


def test_close_issue_not_planned_sets_state_reason() -> None:
    fake_run = _fake_run({})

    close_issue_not_planned("nosetech/project-a", 5, run=fake_run)

    [cmd] = fake_run.calls  # type: ignore[attr-defined]
    assert "state=closed" in cmd and "state_reason=not_planned" in cmd


def test_ensure_labels_creates_only_missing_labels() -> None:
    fake_run = _fake_run([{"name": "bug"}, {"name": "inbox"}])
    defs = (("inbox", "c5def5", "d1"), ("bug", "d73a4a", "d2"), ("other", "ededed", "d3"))

    created = ensure_labels("nosetech/project-a", defs, run=fake_run)

    assert created == ["other"]
    calls = fake_run.calls  # type: ignore[attr-defined]
    assert calls[1][:5] == ["gh", "label", "create", "other", "--repo"]


def test_list_open_milestones_returns_titles_of_open_milestones() -> None:
    calls: list[list[str]] = []

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="v2.0.0\nprototype 0.2.0\n", stderr=""
        )

    assert list_open_milestones("nosetech/project-a", run=run) == ["v2.0.0", "prototype 0.2.0"]
    cmd = calls[0]
    assert cmd[:2] == ["gh", "api"]
    assert "repos/nosetech/project-a/milestones?state=open&per_page=100" in cmd
    assert "--paginate" in cmd


def test_list_open_milestones_returns_empty_when_none() -> None:
    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    assert list_open_milestones("nosetech/project-a", run=run) == []


def test_list_repo_labels_excludes_status_labels() -> None:
    run = _fake_run_raw(
        [{"name": "bug"}, {"name": "status:todo"}, {"name": "needs-human-decision"}]
    )
    assert list_repo_labels("nosetech/project-a", run=run) == ["bug"]
    assert run.calls[0][:3] == ["gh", "label", "list"]  # type: ignore[attr-defined]


def test_update_issue_meta_builds_gh_issue_edit() -> None:
    run = _fake_run_raw("")
    update_issue_meta("o/r", 5, milestone="v1", add_labels=["bug"], remove_labels=["docs"], run=run)
    assert run.calls[0] == [  # type: ignore[attr-defined]
        "gh", "issue", "edit", "5", "--repo", "o/r",
        "--milestone", "v1", "--add-label", "bug", "--remove-label", "docs",
    ]  # fmt: skip
    run = _fake_run_raw("")
    update_issue_meta("o/r", 5, clear_milestone=True, run=run)
    assert "--remove-milestone" in run.calls[0]  # type: ignore[attr-defined]


def test_update_issue_meta_skips_gh_when_nothing_to_change() -> None:
    run = _fake_run_raw("")
    update_issue_meta("o/r", 5, run=run)
    assert run.calls == []  # type: ignore[attr-defined]


# --- 状態タブ単位のページ取得（issue #352） ---


def _gql_node(number: int, **overrides: object) -> dict:
    node = {
        "number": number,
        "title": f"t{number}",
        "state": "OPEN",
        "body": "本文",
        "createdAt": "2026-08-01T00:00:00Z",
        "updatedAt": "2026-08-03T00:00:00Z",
        "labels": {"nodes": [{"name": "status:todo"}, {"name": "bug"}]},
        "milestone": {"title": "v1.0"},
        "comments": {"totalCount": 3, "nodes": [{"body": "最新"}]},
    }
    node.update(overrides)
    return node


def _gql_response(
    nodes: list[dict],
    *,
    has_next: bool = False,
    end_cursor: str | None = "CUR",
    inbox: list[dict] | None = None,
) -> dict:
    data: dict = {
        "page": {
            "pageInfo": {"hasNextPage": has_next, "endCursor": end_cursor},
            "nodes": nodes,
        }
    }
    for i in range(8):
        data[f"c{i}"] = {"issueCount": i * 10}
    if inbox is not None:
        data["inbox"] = {"nodes": inbox}
    return {"data": data}


def _gql_args(cmd: list[str]) -> dict[str, str]:
    """`gh api graphql -f name=value ...`の引数を辞書にする。"""
    args: dict[str, str] = {}
    for i, token in enumerate(cmd):
        if token == "-f":
            name, _, value = cmd[i + 1].partition("=")
            args[name] = value
    return args


def test_issue_filter_query_for_status_label() -> None:
    assert issue_filter_query("o/r", "status:todo") == 'repo:o/r is:issue label:"status:todo"'


def test_issue_filter_query_untagged_excludes_all_status_labels_and_inbox() -> None:
    query = issue_filter_query("o/r", "untagged")
    assert "is:open" in query
    for label in (
        "status:todo",
        "status:in-progress",
        "needs-human-decision",
        "status:in-review",
        "status:closed",
        "inbox",
    ):
        assert f'-label:"{label}"' in query


def test_issue_filter_query_closed_includes_unlabeled_closed() -> None:
    query = issue_filter_query("o/r", "status:closed")
    assert "is:closed" in query
    assert '-label:"status:closed"' not in query
    assert '-label:"status:todo"' in query
    assert '-label:"inbox"' in query


def test_issue_filter_query_open_and_all() -> None:
    assert issue_filter_query("o/r", "open") == (
        'repo:o/r is:issue is:open -label:"status:closed" -label:"inbox"'
    )
    assert issue_filter_query("o/r", "all") == 'repo:o/r is:issue -label:"inbox"'


def test_list_issue_page_converts_nodes_like_issue_list() -> None:
    fake_run = _fake_run_raw(_gql_response([_gql_node(5)], inbox=[]))

    page = list_issue_page("o/r", status="status:todo", run=fake_run)

    assert page.issues == [
        IssueSummary(
            repo="o/r",
            number=5,
            title="t5",
            labels=["status:todo", "bug"],
            comments=[{"body": "最新"}],
            updated_at="2026-08-03T00:00:00Z",
            state="OPEN",
            body="本文",
            created_at="2026-08-01T00:00:00Z",
            milestone="v1.0",
            comments_count=3,
        )
    ]


def test_list_issue_page_handles_missing_milestone_and_empty_body() -> None:
    node = _gql_node(
        6, milestone=None, body=None, comments={"totalCount": 0, "nodes": []}, labels={"nodes": []}
    )
    fake_run = _fake_run_raw(_gql_response([node], inbox=[]))

    [issue] = list_issue_page("o/r", status="status:todo", run=fake_run).issues

    assert issue.milestone is None
    assert issue.body == ""
    assert issue.labels == []
    assert issue.comments == []
    assert issue.comments_count == 0


def test_list_issue_page_builds_search_query_with_sort_and_limit() -> None:
    fake_run = _fake_run_raw(_gql_response([], inbox=[]))

    list_issue_page("o/r", status="status:in-review", sort="asc", run=fake_run)

    [cmd] = fake_run.calls  # type: ignore[attr-defined]
    assert cmd[:3] == ["gh", "api", "graphql"]
    args = _gql_args(cmd)
    assert args["q"] == 'repo:o/r is:issue label:"status:in-review" sort:updated-asc'
    assert "first: 50" in args["query"]
    assert "cursor" not in args


def test_list_issue_page_caps_limit_to_50() -> None:
    fake_run = _fake_run_raw(_gql_response([], inbox=[]))

    list_issue_page("o/r", status="status:todo", limit=200, run=fake_run)

    query = _gql_args(fake_run.calls[0])["query"]  # type: ignore[attr-defined]
    assert "first: 50," in query
    assert "first: 200" not in query


def test_list_issue_page_returns_counts_for_every_filter() -> None:
    fake_run = _fake_run_raw(_gql_response([], inbox=[]))

    page = list_issue_page("o/r", status="status:todo", run=fake_run)

    assert page.counts == {
        "status:todo": 0,
        "status:in-progress": 10,
        "needs-human-decision": 20,
        "status:in-review": 30,
        "untagged": 40,
        "status:closed": 50,
        "open": 60,
        "all": 70,
    }
    args = _gql_args(fake_run.calls[0])  # type: ignore[attr-defined]
    assert args["c0"] == issue_filter_query("o/r", "status:todo")
    assert args["c5"] == issue_filter_query("o/r", "status:closed")


def test_list_issue_page_has_more_with_next_cursor() -> None:
    nodes = [_gql_node(n) for n in range(100, 50, -1)]
    fake_run = _fake_run_raw(_gql_response(nodes, has_next=True, end_cursor="NEXT", inbox=[]))

    page = list_issue_page("o/r", status="status:closed", run=fake_run)

    assert len(page.issues) == 50
    assert page.has_more is True
    assert page.next_cursor == "NEXT"


def test_list_issue_page_exactly_50_without_more() -> None:
    nodes = [_gql_node(n) for n in range(50, 0, -1)]
    fake_run = _fake_run_raw(_gql_response(nodes, has_next=False, end_cursor="END", inbox=[]))

    page = list_issue_page("o/r", status="status:closed", run=fake_run)

    assert len(page.issues) == 50
    assert page.has_more is False
    assert page.next_cursor is None


def test_list_issue_page_empty() -> None:
    fake_run = _fake_run_raw(_gql_response([], end_cursor=None, inbox=[]))

    page = list_issue_page("o/r", status="needs-human-decision", run=fake_run)

    assert page.issues == []
    assert page.has_more is False
    assert page.next_cursor is None


def test_list_issue_page_with_cursor_skips_inbox() -> None:
    fake_run = _fake_run_raw(_gql_response([_gql_node(1)]))

    page = list_issue_page("o/r", status="status:closed", cursor="NEXT", run=fake_run)

    args = _gql_args(fake_run.calls[0])  # type: ignore[attr-defined]
    assert args["cursor"] == "NEXT"
    assert "inbox" not in args
    assert page.inbox is None


def test_list_issue_page_first_page_includes_inbox_candidates() -> None:
    inbox_node = _gql_node(9, labels={"nodes": [{"name": "inbox"}]})
    fake_run = _fake_run_raw(_gql_response([], inbox=[inbox_node]))

    page = list_issue_page("o/r", status="status:todo", run=fake_run)

    assert [i.number for i in page.inbox or []] == [9]
    args = _gql_args(fake_run.calls[0])  # type: ignore[attr-defined]
    assert args["inbox"] == 'repo:o/r is:issue is:open label:"inbox"'


def test_list_issue_page_can_skip_inbox_on_first_page() -> None:
    fake_run = _fake_run_raw(_gql_response([]))

    page = list_issue_page("o/r", status="status:todo", include_inbox=False, run=fake_run)

    assert "inbox" not in _gql_args(fake_run.calls[0])  # type: ignore[attr-defined]
    assert page.inbox is None


def test_list_issue_page_raises_on_graphql_errors() -> None:
    fake_run = _fake_run_raw({"errors": [{"message": "boom"}], "data": None})

    try:
        list_issue_page("o/r", status="status:todo", run=fake_run)
        raise AssertionError("expected CalledProcessError")
    except subprocess.CalledProcessError:
        pass


def test_list_issue_page_rejects_unknown_status() -> None:
    try:
        list_issue_page("o/r", status="bogus", run=_fake_run_raw({}))
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def _transient_error() -> subprocess.CalledProcessError:
    return subprocess.CalledProcessError(
        1,
        "gh",
        stderr="read tcp 192.168.10.101:50361->20.27.177.116:443: read: connection reset by peer",
    )


def _fake_run_failing_then(failures: list[Exception], issues: list[dict]) -> object:
    """最初の`len(failures)`回は例外を送出し、その後は`issues`を返すフェイク。"""
    calls: list[list[str]] = []
    pending = list(failures)

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if pending:
            raise pending.pop(0)
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=json.dumps(issues), stderr=""
        )

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_list_issues_retries_transient_error_with_exponential_backoff(caplog) -> None:  # type: ignore[no-untyped-def]
    # issue #360: connection reset等の一過性エラーは短い間隔でリトライし、周期を失敗させない。
    fake_run = _fake_run_failing_then([_transient_error(), _transient_error()], [_raw_issue(1)])
    sleeps: list[float] = []

    with caplog.at_level("WARNING", logger="orchestrator.github_client"):
        result = list_issues("nosetech/project-a", run=fake_run, sleep=sleeps.append)

    # open取得で2回失敗→3回目で成功、closed取得は1回で成功
    assert len(fake_run.calls) == 4  # type: ignore[attr-defined]
    assert sleeps == [1.0, 2.0]
    assert [i.number for i in result] == [1]
    assert "再試行します" in caplog.text


def test_list_issues_raises_after_transient_retries_exhausted() -> None:
    fake_run = _fake_run_failing_then([_transient_error()] * 3, [])
    sleeps: list[float] = []

    with pytest.raises(subprocess.CalledProcessError):
        list_issues("nosetech/project-a", run=fake_run, sleep=sleeps.append)

    assert len(fake_run.calls) == 3  # type: ignore[attr-defined]
    assert sleeps == [1.0, 2.0]


def test_list_issues_does_not_retry_permanent_error() -> None:
    error = subprocess.CalledProcessError(1, "gh", stderr="HTTP 401: Bad credentials")
    fake_run = _fake_run_failing_then([error], [])
    sleeps: list[float] = []

    with pytest.raises(subprocess.CalledProcessError):
        list_issues("nosetech/project-a", run=fake_run, sleep=sleeps.append)

    assert len(fake_run.calls) == 1  # type: ignore[attr-defined]
    assert sleeps == []


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (_transient_error(), True),
        (subprocess.CalledProcessError(1, "gh", stderr="net/http: TLS handshake timeout"), True),
        (subprocess.CalledProcessError(1, "gh", stderr="HTTP 502: Bad Gateway"), True),
        (subprocess.CalledProcessError(1, "gh", stderr=b"i/o timeout"), True),
        (subprocess.TimeoutExpired("gh", 30), True),
        (subprocess.CalledProcessError(1, "gh", stderr="HTTP 404: Not Found"), False),
        (subprocess.CalledProcessError(1, "gh", stderr=None), False),
        (ValueError("x"), False),
    ],
)
def test_is_transient_gh_error(error: BaseException, expected: bool) -> None:
    assert is_transient_gh_error(error) is expected


def test_get_issue_state_returns_state() -> None:
    run = _fake_run_raw({"state": "CLOSED"})

    assert get_issue_state("nosetech/project-a", 3, run=run) == "CLOSED"
    cmd = run.calls[0]
    assert cmd[:3] == ["gh", "issue", "view"]
    assert cmd[-2:] == ["--json", "state"]
