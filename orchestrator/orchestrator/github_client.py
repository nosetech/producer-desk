"""`gh` CLI経由でのissue一覧取得・コメント投稿・issue作成。

仕様: docs/basic-design.md 2-2（データ取得仕様（ポーリング））・2-3（指示出しAPI共通仕様）
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from orchestrator.aggregation import IssueSummary, PrCandidate
from orchestrator.labels import (
    ACTIVE_STATUS_LABELS,
    INBOX_LABEL,
    STATUS_CLOSED,
    STATUS_IN_PROGRESS,
    STATUS_IN_REVIEW,
    STATUS_LABEL_PRIORITY,
    STATUS_LABELS,
    STATUS_NEEDS_HUMAN_DECISION,
    STATUS_TODO,
)

logger = logging.getLogger(__name__)

ISSUE_LIST_FIELDS = "number,title,labels,comments,updatedAt,state,body,createdAt,milestone"

ISSUE_DETAIL_FIELDS = "body,comments,author,url,createdAt"

# ポーリング（監視系）での取得件数上限（docs/basic-design.md 2-2、issue #352）。
# Openのissueは判断待ち・レビュー待ちの集計、コメント指示・クローズ検知の対象になるため
# 漏れなく取得する（`gh`が内部でページを辿る）。上限に達した場合は黙って切り捨てず警告する。
POLL_OPEN_ISSUE_LIMIT = 1000
# Closedは活動ログ表示と、`status:closed`未付与のクローズ済みissueのクローズ検知に使う
# 直近分のみ取得する（ポーリング間隔内にクローズされる件数はこれを大きく下回る）。
# config/projects.yamlの`poll_closed_issue_limit`で変更できる（issue #360）。この値は
# 未設定時の既定値。body・commentsを含む大きなレスポンスほど通信中の切断に遭いやすいため
# 必要十分な件数に絞る。
POLL_CLOSED_ISSUE_LIMIT = 50

# `gh issue list`の一過性エラー（通信の瞬断・タイムアウト・GitHub側の5xx等）に限った
# リトライ（issue #360）。認証・権限・引数誤り等の恒久的なエラーはリトライしない。
# リトライ回数（初回を除く）と、指数バックオフの初回待機秒数（1秒→2秒…）。
GH_TRANSIENT_RETRY_ATTEMPTS = 2
GH_TRANSIENT_RETRY_BASE_DELAY_SECONDS = 1.0
# `stderr`にこれらのいずれかを含む失敗を一過性とみなす（大文字小文字は区別しない）。
_TRANSIENT_ERROR_PATTERNS: tuple[str, ...] = (
    "connection reset",
    "connection refused",
    "broken pipe",
    "timeout",
    "timed out",
    "tls handshake",
    "unexpected eof",
    "no such host",
    "network is unreachable",
    "temporary failure",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
)

# プロジェクト別issue一覧（画面）の1回あたりの取得件数（既定かつ上限、issue #352）。
ISSUE_PAGE_LIMIT = 50

# 画面の状態タブに対応する取得条件のキー（issue #352）。状態ラベル5種に加え、
# `untagged`（Openで状態ラベル未付与）・`open`（「すべて」で完了を表示しない）・
# `all`（「すべて」で完了も表示）。
ISSUE_FILTER_UNTAGGED = "untagged"
ISSUE_FILTER_OPEN = "open"
ISSUE_FILTER_ALL = "all"
ISSUE_FILTER_KEYS: tuple[str, ...] = (
    STATUS_TODO,
    STATUS_IN_PROGRESS,
    STATUS_NEEDS_HUMAN_DECISION,
    STATUS_IN_REVIEW,
    ISSUE_FILTER_UNTAGGED,
    STATUS_CLOSED,
    ISSUE_FILTER_OPEN,
    ISSUE_FILTER_ALL,
)
ISSUE_SORTS: tuple[str, ...] = ("desc", "asc")

# オーケストレータ自身が投稿したコメントであることを示す不可視マーカー。
# comment_watcher（docs/basic-design.md 2-3「共通仕様」）が自分自身の投稿
# （Agent Runnerの実行結果報告、承認/却下の定型文コメント等）を新規の人間指示
# と誤検知し、無限に再ディスパッチし続けるのを防ぐために付与する
# （HTMLコメントのためissue本文上には表示されない）。
BOT_COMMENT_MARKER = "<!-- producer-desk:bot-comment -->"

RunFn = Callable[..., subprocess.CompletedProcess[str]]
PostCommentFn = Callable[[str, int, str], None]
CreateIssueFn = Callable[[str, str, str], int]
ResolvePrNumberFn = Callable[[str, int], int | None]
ListLinkedPrsFn = Callable[[str, int], list[PrCandidate]]
MergePrFn = Callable[[str, int], None]
CloseIssueFn = Callable[[str, int], None]
GetPrBranchFn = Callable[[str, int], str]
DeleteBranchFn = Callable[[str, str], None]
GetCurrentBranchFn = Callable[[str], str]
FindOpenPrByBranchFn = Callable[[str, str], dict | None]
AppendPrIssueReferenceFn = Callable[[str, int, int, str], None]
GetIssueDetailFn = Callable[[str, int], dict]
GetIssueStateFn = Callable[[str, int], str]
ListOpenMilestonesFn = Callable[[str], list[str]]
ListRepoLabelsFn = Callable[[str], list[str]]
UpdateIssueMetaFn = Callable[..., None]
GetPrStatusCheckRollupFn = Callable[[str, int], list[dict]]


SleepFn = Callable[[float], None]


def is_transient_gh_error(error: BaseException) -> bool:
    """`gh`の失敗が、時間をおけば成功しうる一過性のもの（通信の瞬断・5xx等）か（issue #360）。"""
    if isinstance(error, subprocess.TimeoutExpired):
        return True
    if not isinstance(error, subprocess.CalledProcessError):
        return False
    stderr = error.stderr or ""
    if isinstance(stderr, bytes):
        stderr = stderr.decode(errors="replace")
    lowered = stderr.lower()
    return any(pattern in lowered for pattern in _TRANSIENT_ERROR_PATTERNS)


def _gh_issue_list(
    repo: str, state: str, limit: int, run: RunFn, sleep: SleepFn = time.sleep
) -> list[dict]:
    """`gh issue list`を実行する。一過性エラーに限り指数バックオフでリトライする（issue #360）。

    リトライしても失敗した場合・恒久的なエラーの場合は、最後の例外をそのまま伝播する。
    """
    for attempt in range(GH_TRANSIENT_RETRY_ATTEMPTS + 1):
        try:
            return _run_gh_issue_list(repo, state, limit, run)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            if attempt >= GH_TRANSIENT_RETRY_ATTEMPTS or not is_transient_gh_error(e):
                raise
            delay = GH_TRANSIENT_RETRY_BASE_DELAY_SECONDS * (2**attempt)
            stderr = (e.stderr or "") if isinstance(e, subprocess.CalledProcessError) else ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            logger.warning(
                "%s の%sのissue取得が一過性エラーで失敗しました。%.0f秒後に再試行します"
                "（%d/%d回目）: %s",
                repo,
                state,
                delay,
                attempt + 1,
                GH_TRANSIENT_RETRY_ATTEMPTS,
                stderr.strip()[:200] or type(e).__name__,
            )
            sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def _run_gh_issue_list(repo: str, state: str, limit: int, run: RunFn) -> list[dict]:
    result = run(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            state,
            "--json",
            ISSUE_LIST_FIELDS,
            "--limit",
            str(limit),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def _to_issue_summary(repo: str, issue: dict) -> IssueSummary:
    return IssueSummary(
        repo=repo,
        number=issue["number"],
        title=issue["title"],
        labels=[label["name"] for label in issue["labels"]],
        comments=issue["comments"],
        updated_at=issue["updatedAt"],
        state=issue["state"],
        body=issue.get("body") or "",
        created_at=issue.get("createdAt") or "",
        milestone=(issue.get("milestone") or {}).get("title"),
    )


def list_issues(
    repo: str,
    *,
    run: RunFn = subprocess.run,
    closed_limit: int | None = None,
    sleep: SleepFn = time.sleep,
) -> list[IssueSummary]:
    """ポーリング用に、対象リポジトリのOpenのissue全件と直近のClosedのissueを取得する。

    `gh issue list --state open --limit 1000` と `--state closed --limit <closed_limit>`
    の結合（issue #352）。`closed_limit`は`config/projects.yaml`の
    `poll_closed_issue_limit`（未指定時は`POLL_CLOSED_ISSUE_LIMIT`、issue #360）。
    Openは判断待ち・レビュー待ちの集計やコメント指示・クローズ検知から
    漏れないよう全件、Closedはクローズ検知による`status:closed`への遷移
    （close_watcher.py）・活動ログでの「完了」表示（docs/basic-design.md 2-2）に必要な
    直近分に限る。どちらかの取得に失敗した場合は例外をそのまま伝播し、部分的な結果は
    返さない（「issueが消えた」と誤認させないため）。
    """
    open_issues = _gh_issue_list(repo, "open", POLL_OPEN_ISSUE_LIMIT, run, sleep)
    if len(open_issues) >= POLL_OPEN_ISSUE_LIMIT:
        logger.warning(
            "%s のOpenのissueが取得上限（%d件）に達しました。上限を超える分は監視対象外になります",
            repo,
            POLL_OPEN_ISSUE_LIMIT,
        )
    closed_issues = _gh_issue_list(
        repo,
        "closed",
        POLL_CLOSED_ISSUE_LIMIT if closed_limit is None else closed_limit,
        run,
        sleep,
    )
    seen: set[int] = set()
    result: list[IssueSummary] = []
    for issue in [*open_issues, *closed_issues]:
        # Open取得とClosed取得の間に状態が変わったissueは両方に現れうるため、先勝ちで重複を除く。
        if issue["number"] in seen:
            continue
        seen.add(issue["number"])
        result.append(_to_issue_summary(repo, issue))
    return result


@dataclass
class IssuePage:
    """プロジェクト別issue一覧の1ページ分（issue #352）。"""

    issues: list[IssueSummary]
    next_cursor: str | None
    has_more: bool
    # 状態タブごとの全件数（`ISSUE_FILTER_KEYS`の各キー）。
    counts: dict[str, int]
    # 初回（カーソルなし）のみ。OPENのinbox項目の候補（`is_inbox_issue`での絞り込み前）。
    inbox: list[IssueSummary] | None = None


ListIssuePageFn = Callable[..., IssuePage]


def _quote_label(label: str) -> str:
    return f'label:"{label}"'


def issue_filter_query(repo: str, status: str) -> str:
    """状態タブのキーを、GitHub検索（`search(type: ISSUE)`）のクエリ文字列に変換する。

    `build_project_issues`の分類（状態ラベルは`STATUS_LABEL_PRIORITY`で1つに決まる、
    クローズ済みで状態ラベル未付与は「完了」、inbox項目は一覧から除く）に合わせる。
    検索ではラベルの優先順位を表現できないため、状態ラベルが複数共存する異常時は
    複数のタブに現れうる。inbox項目（`inbox`ラベルかつ状態ラベル未付与）は、状態ラベル
    を持たない条件のタブ（タグなし・完了・すべて）で`-label:inbox`により除く。
    """
    base = f"repo:{repo} is:issue"
    if status == ISSUE_FILTER_UNTAGGED:
        excluded = " ".join(f"-{_quote_label(label)}" for label in STATUS_LABEL_PRIORITY)
        return f"{base} is:open {excluded} -{_quote_label(INBOX_LABEL)}"
    if status == STATUS_CLOSED:
        # `status:closed`付き、またはクローズ済みで状態ラベル未付与のissue。Openのまま
        # `status:closed`が残る異常なissueは、検索でOR条件を表現できないため対象外とする。
        excluded = " ".join(
            f"-{_quote_label(label)}" for label in STATUS_LABEL_PRIORITY if label != STATUS_CLOSED
        )
        return f"{base} is:closed {excluded} -{_quote_label(INBOX_LABEL)}"
    if status == ISSUE_FILTER_OPEN:
        return f"{base} is:open -{_quote_label(STATUS_CLOSED)} -{_quote_label(INBOX_LABEL)}"
    if status == ISSUE_FILTER_ALL:
        return f"{base} -{_quote_label(INBOX_LABEL)}"
    if status in ACTIVE_STATUS_LABELS:
        return f"{base} {_quote_label(status)}"
    raise ValueError(f"未知の状態です: {status}")


_ISSUE_NODE_FIELDS = """
... on Issue {
  number title state body createdAt updatedAt
  labels(first: 100) { nodes { name } }
  milestone { title }
  comments(last: 1) { totalCount nodes { body createdAt url author { login } } }
}
"""


def _graphql_issue_to_summary(repo: str, node: dict) -> IssueSummary:
    """GraphQLの`Issue`を`IssueSummary`に変換する（`gh issue list --json`の変換と同形）。

    コメントは一覧で使う最新1件（CI待ち・孤立判定用）のみ取得し、件数は`totalCount`を
    `comments_count`に入れる。
    """
    comments = node.get("comments") or {}
    return IssueSummary(
        repo=repo,
        number=node["number"],
        title=node["title"],
        labels=[label["name"] for label in (node.get("labels") or {}).get("nodes") or []],
        comments=list(comments.get("nodes") or []),
        updated_at=node["updatedAt"],
        state=node["state"],
        body=node.get("body") or "",
        created_at=node.get("createdAt") or "",
        milestone=(node.get("milestone") or {}).get("title"),
        comments_count=comments.get("totalCount", 0),
    )


def list_issue_page(
    repo: str,
    *,
    status: str,
    sort: str = "desc",
    limit: int = ISSUE_PAGE_LIMIT,
    cursor: str | None = None,
    include_inbox: bool = True,
    run: RunFn = subprocess.run,
) -> IssuePage:
    """状態タブ1つ分のissueを、更新日時順に最大`limit`件（上限50件）取得する（issue #352）。

    GitHubのGraphQL検索（`gh api graphql`）を使い、ページングは`pageInfo.endCursor`を
    `cursor`として渡して続きを取得する。並び順はサーバー側（検索の`sort:updated-*`）で
    決めるため、追加取得分を末尾に足しても順序は崩れない。同じクエリ内で各タブの件数
    （`issueCount`）も取得する。初回（`cursor`なし）は`include_inbox`ならinbox項目の候補も取得する。
    """
    if status not in ISSUE_FILTER_KEYS:
        raise ValueError(f"未知の状態です: {status}")
    if sort not in ISSUE_SORTS:
        raise ValueError(f"未知の並び順です: {sort}")
    limit = max(1, min(limit, ISSUE_PAGE_LIMIT))
    sort_qualifier = f"sort:updated-{sort}"

    variables: dict[str, str] = {"q": f"{issue_filter_query(repo, status)} {sort_qualifier}"}
    fields = [
        f"""page: search(query: $q, type: ISSUE, first: {limit}, after: $cursor) {{
  pageInfo {{ hasNextPage endCursor }}
  nodes {{ {_ISSUE_NODE_FIELDS} }}
}}"""
    ]
    count_aliases: dict[str, str] = {}
    for i, key in enumerate(ISSUE_FILTER_KEYS):
        alias = f"c{i}"
        count_aliases[alias] = key
        variables[alias] = issue_filter_query(repo, key)
        fields.append(f"{alias}: search(query: ${alias}, type: ISSUE, first: 0) {{ issueCount }}")
    if cursor is None and include_inbox:
        variables["inbox"] = f"repo:{repo} is:issue is:open {_quote_label(INBOX_LABEL)}"
        fields.append(
            "inbox: search(query: $inbox, type: ISSUE, first: 100) "
            f"{{ nodes {{ {_ISSUE_NODE_FIELDS} }} }}"
        )
    params = ", ".join(f"${name}: String!" for name in variables)
    query = f"query({params}, $cursor: String) {{\n" + "\n".join(fields) + "\n}"

    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    for name, value in variables.items():
        cmd += ["-f", f"{name}={value}"]
    if cursor is not None:
        cmd += ["-f", f"cursor={cursor}"]
    result = run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(result.stdout)
    if data.get("errors"):
        raise subprocess.CalledProcessError(
            1, cmd, output=result.stdout, stderr=str(data["errors"])
        )
    data = data["data"]

    page = data["page"]
    page_info = page.get("pageInfo") or {}
    has_more = bool(page_info.get("hasNextPage"))
    inbox = None
    if "inbox" in data:
        inbox = [
            _graphql_issue_to_summary(repo, node)
            for node in data["inbox"].get("nodes") or []
            if node
        ]
    return IssuePage(
        issues=[_graphql_issue_to_summary(repo, node) for node in page.get("nodes") or [] if node],
        next_cursor=page_info.get("endCursor") if has_more else None,
        has_more=has_more,
        counts={key: data[alias]["issueCount"] for alias, key in count_aliases.items()},
        inbox=inbox,
    )


def list_open_milestones(repo: str, *, run: RunFn = subprocess.run) -> list[str]:
    """対象リポジトリのオープン中マイルストーンのタイトル一覧を取得する（issue #308）。

    `gh issue list`の`milestone`には状態（open/closed）が含まれないため、
    `gh api repos/{repo}/milestones?state=open --paginate`で別途取得する。
    """
    result = run(
        [
            "gh",
            "api",
            f"repos/{repo}/milestones?state=open&per_page=100",
            "--paginate",
            "--jq",
            ".[].title",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in result.stdout.splitlines() if line]


def list_repo_labels(repo: str, *, run: RunFn = subprocess.run) -> list[str]:
    """リポジトリのラベル名一覧を取得する（issue #305）。状態ラベル5種は除外する。"""
    result = run(
        ["gh", "label", "list", "--repo", repo, "--json", "name", "--limit", "500"],
        capture_output=True,
        text=True,
        check=True,
    )
    names = [label["name"] for label in json.loads(result.stdout)]
    return [name for name in names if name not in STATUS_LABELS]


def update_issue_meta(
    repo: str,
    issue_number: int,
    *,
    milestone: str | None = None,
    clear_milestone: bool = False,
    add_labels: Iterable[str] = (),
    remove_labels: Iterable[str] = (),
    run: RunFn = subprocess.run,
) -> None:
    """issueのマイルストーン・ラベルを`gh issue edit`で更新する（issue #305）。

    `milestone`指定でそのタイトルのマイルストーンを設定、`clear_milestone`で解除。
    どちらも未指定ならマイルストーンは変更しない。変更が何も無ければ`gh`は呼ばない。
    """
    cmd = ["gh", "issue", "edit", str(issue_number), "--repo", repo]
    if milestone is not None:
        cmd += ["--milestone", milestone]
    elif clear_milestone:
        cmd.append("--remove-milestone")
    for label in add_labels:
        cmd += ["--add-label", label]
    for label in remove_labels:
        cmd += ["--remove-label", label]
    if len(cmd) == 6:
        return
    run(cmd, capture_output=True, text=True, check=True)


def get_issue_detail(repo: str, issue_number: int, *, run: RunFn = subprocess.run) -> dict:
    """単一issueの本文とコメントを取得する（`gh issue view --json ...`、issue #231）。

    issue一覧には本文・コメント全文を載せないため、返信UIの引用表示用にオンデマンドで取得する。
    `comments` は `gh issue list --json comments` と同形式（body/createdAt/author/url）。
    """
    result = run(
        [
            "gh",
            "issue",
            "view",
            str(issue_number),
            "--repo",
            repo,
            "--json",
            ISSUE_DETAIL_FIELDS,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    raw = json.loads(result.stdout)
    return {
        "repo": repo,
        "number": issue_number,
        "body": raw.get("body") or "",
        "author": raw.get("author"),
        "created_at": raw.get("createdAt"),
        "url": raw.get("url"),
        "comments": raw.get("comments") or [],
    }


def get_issue_state(repo: str, issue_number: int, *, run: RunFn = subprocess.run) -> str:
    """単一issueの状態（`OPEN`/`CLOSED`）を取得する（`gh issue view --json state`、issue #357）。

    キャッシュ済み一覧の古い状態に依存せず、ラベル付与前に最新の状態を確認するために使う。
    """
    result = run(
        ["gh", "issue", "view", str(issue_number), "--repo", repo, "--json", "state"],
        capture_output=True,
        text=True,
        check=True,
    )
    return str(json.loads(result.stdout).get("state") or "")


def post_comment(repo: str, issue_number: int, body: str, *, run: RunFn = subprocess.run) -> None:
    """issueにコメントを投稿する（`gh api repos/{repo}/issues/{issue_number}/comments`）。

    投稿本文には `BOT_COMMENT_MARKER` を付与する（comment_watcherによる誤検知防止）。
    """
    marked_body = f"{body}\n\n{BOT_COMMENT_MARKER}"
    run(
        ["gh", "api", f"repos/{repo}/issues/{issue_number}/comments", "-f", f"body={marked_body}"],
        capture_output=True,
        text=True,
        check=True,
    )


def create_issue(repo: str, title: str, body: str, *, run: RunFn = subprocess.run) -> int:
    """issueを作成し、issue番号を返す（`gh api repos/{repo}/issues`）。"""
    result = run(
        ["gh", "api", f"repos/{repo}/issues", "-f", f"title={title}", "-f", f"body={body}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)["number"]


def update_issue(
    repo: str, issue_number: int, title: str, body: str, *, run: RunFn = subprocess.run
) -> None:
    """issueのタイトルと本文を更新する（`gh api -X PATCH`、issue #288）。"""
    run(
        [
            "gh",
            "api",
            "-X",
            "PATCH",
            f"repos/{repo}/issues/{issue_number}",
            "-f",
            f"title={title}",
            "-f",
            f"body={body}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )


def close_issue_not_planned(repo: str, issue_number: int, *, run: RunFn = subprocess.run) -> None:
    """issueを`not planned`でクローズする（inbox項目の削除、issue #288）。"""
    run(
        [
            "gh",
            "api",
            "-X",
            "PATCH",
            f"repos/{repo}/issues/{issue_number}",
            "-f",
            "state=closed",
            "-f",
            "state_reason=not_planned",
        ],
        capture_output=True,
        text=True,
        check=True,
    )


def ensure_labels(
    repo: str, defs: Iterable[tuple[str, str, str]], *, run: RunFn = subprocess.run
) -> list[str]:
    """リポジトリに無いラベルのみ作成する（冪等、issue #288）。作成したラベル名を返す。"""
    result = run(
        ["gh", "label", "list", "--repo", repo, "--json", "name", "--limit", "500"],
        capture_output=True,
        text=True,
        check=True,
    )
    existing = {label["name"] for label in json.loads(result.stdout)}
    created: list[str] = []
    for name, color, description in defs:
        if name in existing:
            continue
        run(
            [
                "gh",
                "label",
                "create",
                name,
                "--repo",
                repo,
                "--color",
                color,
                "--description",
                description,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        created.append(name)
    return created


# PR本文の「closeする意図」を示すキーワード（GitHubのclosing keywords）。直後の`#N`が
# 数字で続く場合（`#770`等）は別issueへの参照のため除外する。`#77で`のような日本語
# 直後の参照（issue #82のCJK境界問題）でもマッチさせるため、本文を直接検索する。
_CLOSING_KEYWORD_PATTERN = r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+#{issue_number}(?!\d)"

LINKED_PR_LIST_FIELDS = (
    "number,title,url,isDraft,headRefName,baseRefName,body,closingIssuesReferences"
)
LINKED_PR_LIST_LIMIT = 100


def list_linked_prs(
    repo: str, issue_number: int, *, run: RunFn = subprocess.run
) -> list[PrCandidate]:
    """issueの「対応PR」（そのissueをcloseする意図のOPEN PR）候補を返す（issue #206）。

    対象リポジトリのOPEN PR一覧のうち、次のいずれかを満たすものを候補とする。
    - GraphQLの`closingIssuesReferences`（PR→closeされるissue）に当該issueが含まれる
    - PR本文に`Closes|Fixes|Resolves #N`（直後が数字でない）が含まれる
      （issue #82のCJK境界問題でGitHub側の参照解析が効かないケースの補完）

    単にPR本文・コメントで`#N`に言及しただけのPR（`cross-referenced`イベントの
    発生源になるが対応PRとは限らない）や、マージ済み・クローズ済みPRは含めない。
    返り値の順序は`gh pr list`の順（作成の新しい順）。
    """
    result = run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--json",
            LINKED_PR_LIST_FIELDS,
            "--limit",
            str(LINKED_PR_LIST_LIMIT),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    closing_pattern = re.compile(
        _CLOSING_KEYWORD_PATTERN.format(issue_number=issue_number), re.IGNORECASE
    )
    candidates: list[PrCandidate] = []
    for pr in json.loads(result.stdout):
        closing_numbers = {ref.get("number") for ref in pr.get("closingIssuesReferences") or []}
        if issue_number not in closing_numbers and not closing_pattern.search(pr.get("body") or ""):
            continue
        candidates.append(
            PrCandidate(
                number=pr["number"],
                title=pr.get("title", ""),
                url=pr.get("url", ""),
                is_draft=bool(pr.get("isDraft", False)),
                head_ref_name=pr.get("headRefName", ""),
                base_ref_name=pr.get("baseRefName", ""),
            )
        )
    return candidates


def resolve_pr_number(repo: str, issue_number: int, *, run: RunFn = subprocess.run) -> int | None:
    """issueの対応PRを一意に特定できる場合のみ、そのPR番号を返す（issue #206）。

    `list_linked_prs`の候補がちょうど1件ならその番号、0件または2件以上なら`None`。
    以前の「最後のcross-referenceを採用」「`updatedAt`最新を採用」は誤ったPRを
    選びうるため廃止した。複数候補の扱い（ユーザー選択）は呼び出し元が
    `list_linked_prs`の候補一覧を使って行う。
    """
    candidates = list_linked_prs(repo, issue_number, run=run)
    if len(candidates) == 1:
        return candidates[0].number
    return None


def get_current_branch(worktree_path: str, *, run: RunFn = subprocess.run) -> str:
    """worktreeのカレントブランチ名を取得する。

    `git -C {worktree_path} rev-parse --abbrev-ref HEAD`相当。`resolve_pr_number`が
    解決できなかった場合のフォールバック（issue #144）で、Agent Runnerセッション
    終了時点のworktreeのカレントブランチをPR特定の手がかりとして使う。
    """
    result = run(
        ["git", "-C", worktree_path, "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def find_open_pr_by_branch(repo: str, branch: str, *, run: RunFn = subprocess.run) -> dict | None:
    """指定ブランチをheadとするOPEN PRを検索する（issue #144）。

    `gh pr list --head {branch} --state open --json number,body`相当。1ブランチにつき
    OPEN PRは高々1件のはずという運用上の前提（`docs/basic-design.md`の開発ワークフロー）
    のため、0件または複数件ヒットした場合は一意に特定できないとみなし`None`を返す。
    """
    result = run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            repo,
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,body",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    prs = json.loads(result.stdout)
    if len(prs) != 1:
        return None
    return prs[0]


def append_pr_issue_reference(
    repo: str,
    pr_number: int,
    issue_number: int,
    existing_body: str,
    *,
    run: RunFn = subprocess.run,
) -> None:
    """PR本文の末尾に`Closes #<issue番号>`を追記する（issue #144）。

    既存本文をまるごと上書きするのではなく末尾に追記する。これによりGitHub側の
    cross-referenceイベントが新たに生成され、以降のポーリングでは通常の
    `resolve_pr_number`の解決経路（cross-referenceイベント方式）でも解決できるようになる。
    """
    new_body = f"{existing_body}\n\nCloses #{issue_number}"
    run(
        ["gh", "pr", "edit", str(pr_number), "--repo", repo, "--body", new_body],
        capture_output=True,
        text=True,
        check=True,
    )


def get_pr_status_check_rollup(
    repo: str, pr_number: int, *, run: RunFn = subprocess.run
) -> list[dict]:
    """PRのCIチェック結果一覧を取得する（`gh pr view --json statusCheckRollup`）。

    issue #173: `orchestrator.ci_watcher`がCI完了待機中のissueについて、対象PRの
    CIが完了したかどうかをポーリングで確認するために使う。返り値の各要素は
    GitHub Checks API由来（`status`: `QUEUED`/`IN_PROGRESS`/`COMPLETED`等）と、
    レガシーなCommit Status API由来（`state`: `PENDING`/`SUCCESS`/`FAILURE`等）の
    いずれかの形を取り得る（`gh`のGraphQLクエリがcheck run/status contextを
    区別せず同一フィールドに混在させて返すため）。`statusCheckRollup`が存在しない
    （CIが1件も設定されていない）場合は空リストを返す。
    """
    result = run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo, "--json", "statusCheckRollup"],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(result.stdout)
    rollup = data.get("statusCheckRollup")
    return rollup if isinstance(rollup, list) else []


def merge_pr(repo: str, pr_number: int, *, run: RunFn = subprocess.run) -> None:
    """PRをsquash mergeする（`gh pr merge --squash --repo {repo} {pr_number}`）。"""
    run(
        ["gh", "pr", "merge", "--squash", "--repo", repo, str(pr_number)],
        capture_output=True,
        text=True,
        check=True,
    )


def get_pr_branch(repo: str, pr_number: int, *, run: RunFn = subprocess.run) -> str:
    """PRのheadブランチ名を取得する（`gh api repos/{repo}/pulls/{pr_number}`のhead.ref）。"""
    result = run(
        ["gh", "api", f"repos/{repo}/pulls/{pr_number}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)["head"]["ref"]


def delete_branch(repo: str, branch: str, *, run: RunFn = subprocess.run) -> None:
    """ブランチを削除する（`gh api -X DELETE repos/{repo}/git/refs/heads/{branch}`）。

    squash merge済みPRのheadブランチの後始末として、レビュー承認時のマージ・issueクローズ
    成功後に呼び出される想定（issue #72）。この処理自体の失敗（保護ブランチ設定・既に削除済み
    等）は呼び出し元（instruct.py）で握りつぶされ、マージ・issueクローズの成功には影響しない。
    """
    run(
        ["gh", "api", "-X", "DELETE", f"repos/{repo}/git/refs/heads/{branch}"],
        capture_output=True,
        text=True,
        check=True,
    )


def close_issue(repo: str, issue_number: int, *, run: RunFn = subprocess.run) -> None:
    """issueを明示的にクローズする（`gh issue close --repo {repo} {issue_number}`）。

    PR本文の`Closes #<issue番号>`によるGitHubの自動クローズは、そのPRが
    リポジトリの**デフォルトブランチ**にマージされた場合にのみ発動する。本プロジェクトの
    ワークフローはPRを`develop`（デフォルトブランチは`master`）にマージするため自動クローズが
    発動せず、issueが開いたまま残る不具合が確認された（issue #58）。そのためレビュー承認時の
    squash merge成功後は、GitHub側の自動クローズに依存せずここで明示的にクローズする。
    """
    run(
        ["gh", "issue", "close", "--repo", repo, str(issue_number)],
        capture_output=True,
        text=True,
        check=True,
    )


# `gh issue comment --attach`（issue #218）が使える最小バージョン。
GH_ATTACH_MIN_VERSION = (2, 99, 0)


def gh_supports_attach(*, run: RunFn = subprocess.run) -> bool | None:
    """実行ホストの`gh`が`--attach`に対応するバージョンか。バージョンを判定できなければNone。"""
    try:
        result = run(["gh", "--version"], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    match = re.search(r"gh version (\d+)\.(\d+)\.(\d+)", result.stdout)
    if match is None:
        return None
    return tuple(int(g) for g in match.groups()) >= GH_ATTACH_MIN_VERSION


# issue #301: ダッシュボードから添付付きで投稿する場合の関数型。
PostCommentWithAttachmentsFn = Callable[[str, int, str, list[str]], None]
CreateIssueWithAttachmentsFn = Callable[[str, str, str, list[str]], int]
_ISSUE_URL = re.compile(r"https://[^\s]+/issues/(\d+)")


def _attach_args(paths: list[str]) -> list[str]:
    # `--attach`は`<file>#<alt>`形式のため、パスに`#`があると代替テキストとして解釈される。
    # 保存先はサーバ採番の`<uuid>.<ext>`で`#`を含まないが、念のため拒否する。
    args: list[str] = []
    for path in paths:
        if "#" in path:
            raise ValueError(f"添付のパスに#は使えません: {path}")
        args += ["--attach", path]
    return args


def post_comment_with_attachments(
    repo: str,
    issue_number: int,
    body: str,
    paths: list[str],
    *,
    run: RunFn = subprocess.run,
) -> None:
    """画像・動画を添付したコメントを投稿する（`gh issue comment --attach`、gh v2.99.0以降）。

    本文には`post_comment`と同じく`BOT_COMMENT_MARKER`を付ける（comment_watcherの二重検知防止）。
    本文は標準入力（`--body-file -`）で渡す。
    """
    marked_body = f"{body}\n\n{BOT_COMMENT_MARKER}" if body else BOT_COMMENT_MARKER
    run(
        [
            "gh",
            "issue",
            "comment",
            str(issue_number),
            "--repo",
            repo,
            "--body-file",
            "-",
            *_attach_args(paths),
        ],
        input=marked_body,
        capture_output=True,
        text=True,
        check=True,
    )


def create_issue_with_attachments(
    repo: str,
    title: str,
    body: str,
    paths: list[str],
    *,
    run: RunFn = subprocess.run,
) -> int:
    """画像・動画を本文に添付したissueを作成し、issue番号を返す（`gh issue create --attach`）。

    一部の添付だけ失敗した場合、ghはissueを作成したうえで非0終了しURLを出力する。issueは
    既にあるため、二重作成を避けてそのissue番号を返す（警告ログのみ）。URLが無ければ失敗とする。
    """
    result = run(
        [
            "gh",
            "issue",
            "create",
            "--repo",
            repo,
            "--title",
            title,
            "--body-file",
            "-",
            *_attach_args(paths),
        ],
        input=body,
        capture_output=True,
        text=True,
        check=False,
    )
    match = _ISSUE_URL.search(result.stdout or "")
    if match is None:
        raise subprocess.CalledProcessError(
            result.returncode or 1, result.args, result.stdout, result.stderr
        )
    if result.returncode != 0:
        logging.getLogger(__name__).warning(
            "%s のissue作成で一部の添付に失敗しました: %s", repo, (result.stderr or "").strip()
        )
    return int(match.group(1))


def gh_issue_create_supports_attach(*, run: RunFn = subprocess.run) -> bool:
    """`gh issue create`が`--attach`に対応しているか（`--help`に記載があるか）。"""
    try:
        result = run(["gh", "issue", "create", "--help"], capture_output=True, text=True)
    except OSError:
        return False
    return "--attach" in (result.stdout or "") + (result.stderr or "")
