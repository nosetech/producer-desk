"""ダッシュボードからの指示（承認/自由記述/新規タスク作成）を処理する。

仕様: docs/basic-design.md 2-3（指示出しAPI）・5-3（内部処理フロー）
HTTPに依存しないビジネスロジックとして実装し、server.pyから呼び出す。
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from orchestrator.aggregation import IssueSummary, PrCandidate, latest_limit_wait
from orchestrator.dispatch_queue import DispatchQueue
from orchestrator.github_client import (
    CloseIssueFn,
    CreateIssueFn,
    CreateIssueWithAttachmentsFn,
    DeleteBranchFn,
    GetIssueStateFn,
    GetPrBranchFn,
    ListLinkedPrsFn,
    MergePrFn,
    PostCommentFn,
    PostCommentWithAttachmentsFn,
)
from orchestrator.github_client import close_issue as gh_close_issue
from orchestrator.github_client import delete_branch as gh_delete_branch
from orchestrator.github_client import get_pr_branch as gh_get_pr_branch
from orchestrator.github_client import list_linked_prs as gh_list_linked_prs
from orchestrator.github_client import merge_pr as gh_merge_pr
from orchestrator.inbox import UpdateIssueFn
from orchestrator.labels import (
    INBOX_LABEL,
    STATUS_CLOSED,
    STATUS_IN_PROGRESS,
    STATUS_IN_REVIEW,
    STATUS_LABELS,
    STATUS_NEEDS_HUMAN_DECISION,
    STATUS_TODO,
    AddLabelFn,
    GetLabelsFn,
    RemoveLabelFn,
    resolve_instruction_label,
    transition_label,
)
from orchestrator.limit_wait import LIMIT_WAIT_CANCEL_MARKER
from orchestrator.media_uploads import SavedAttachment, append_attachment_paths
from orchestrator.process_errors import format_process_error
from orchestrator.prompts import PromptSpec, load_prompt_text
from orchestrator.worktree import SyncWorktreeFn
from orchestrator.worktree import sync_worktree_after_branch_delete as gh_sync_worktree

APPROVE_DEFAULT_MESSAGE = "承認します。進めてください。"

# issue #149: 判断待ちの承認時（ダッシュボードの承認はmessageを持たない）に、issue
# コメントとして投稿される定型文。Agent Runnerへの指示としてそのまま渡るため、
# 他のプロンプトと同様ダッシュボードから編集できるようにする
# （必須トークン・プレースホルダは無し）。
APPROVE_DEFAULT_MESSAGE_SPEC = PromptSpec(
    key="approve_default_message",
    title="判断待ち承認時の定型コメント",
    description=(
        "判断待ち（needs-human-decision）のissueを承認したときにissueへ投稿される"
        "定型文。レビュー待ち（status:in-review）の承認ではコメントは投稿されず、"
        "PRのマージのみが行われるため、この文言は使われない"
    ),
    default=APPROVE_DEFAULT_MESSAGE,
    placeholders=(),  # issueコメントとしてそのまま投稿され、展開されない
)

logger = logging.getLogger(__name__)

Action = Literal["approve", "instruct"]
Dispatch = Literal["immediate", "queued"]

# ダッシュボードの段階表示（ComposerBar/DecisionCard/ReviewCard）向けに、処理の
# 進み具合を1ステップ完了するたびに通知するコールバック。`stage`は"comment"/
# "label"/"issue"/"dispatch"/"merge"/"close"/"branch_delete"/"worktree_sync"の
# いずれか（server.pyのProgressStoreがこれをそのままポーリングレスポンスに詰める）。
# ブランチ削除・worktree同期は失敗しても処理全体は成功扱いになるため、その場合は
# 成功時と区別できるよう`${stage}_skipped`を通知する。
# comment_watcher.py等、ダッシュボード操作を経由しない呼び出し元ではデフォルトの
# no-opのまま使われる。
OnStageFn = Callable[[str], None]


def _noop_on_stage(stage: str) -> None:
    pass


class ReviewMergeError(RuntimeError):
    """レビュー承認時、対象issueに紐づくPRが見つからない場合に送出する（issue #58）。"""


class NotNeedsHumanDecisionError(RuntimeError):
    """判断待ち（needs-human-decision）でないissueをレビュー待ちへ変更しようとした場合に送出する。"""


def handle_mark_in_review(
    repo: str,
    issue_number: int,
    *,
    get_labels: GetLabelsFn,
    add_label: AddLabelFn,
    remove_label: RemoveLabelFn,
    on_stage: OnStageFn = _noop_on_stage,
) -> None:
    """判断待ちのissueをUI操作でレビュー待ち（status:in-review）へ変更する（issue #274）。

    AIの遷移漏れによる誤遷移を人間が直すための操作。ラベル変更のみを行い、
    AIへの指示コメントの投稿・ディスパッチは行わない。現在のラベルが
    needs-human-decisionでない場合は`NotNeedsHumanDecisionError`を送出する。
    """
    if STATUS_NEEDS_HUMAN_DECISION not in get_labels(repo, issue_number):
        raise NotNeedsHumanDecisionError(
            f"{repo}#{issue_number} は判断待ちではないため、レビュー待ちへ変更できません"
        )

    def remove_and_notify(r: str, n: int, label: str) -> None:
        remove_label(r, n, label)
        on_stage("remove")

    def add_and_notify(r: str, n: int, label: str) -> None:
        add_label(r, n, label)
        on_stage("add")

    transition_label(
        repo,
        issue_number,
        STATUS_IN_REVIEW,
        get_labels=get_labels,
        add_label=add_and_notify,
        remove_label=remove_and_notify,
    )


class NotUntaggedError(RuntimeError):
    """状態ラベル未付与（タグなし）のOPENなissueでないものをtodoにしようとした場合に送出する。"""


def handle_mark_todo(
    repo: str,
    issue_number: int,
    *,
    get_labels: GetLabelsFn,
    get_issue_state: GetIssueStateFn,
    add_label: AddLabelFn,
    remove_label: RemoveLabelFn,
    on_stage: OnStageFn = _noop_on_stage,
) -> None:
    """タグなし（管理対象外）のissueにUI操作で`status:todo`を付与する（issue #357）。

    人間が明示的にproducer-deskの管理対象へ加えるための操作。ラベル変更のみを行い、
    AIへの指示コメントの投稿・ディスパッチは行わない。対象は「OPENで、5つの状態ラベルが
    いずれも無く、`inbox`ラベルも無い」issueに限り、それ以外は`NotUntaggedError`を送出する
    （状態ラベルは排他的なため付け替えはしない。inbox項目は昇格フローが正）。
    """
    current = get_labels(repo, issue_number)
    if current & STATUS_LABELS:
        raise NotUntaggedError(
            f"{repo}#{issue_number} には既に状態ラベルが付与されているため、todoにできません"
        )
    if INBOX_LABEL in current:
        raise NotUntaggedError(
            f"{repo}#{issue_number} はinbox項目のため、todoにできません"
            "（昇格で管理対象にしてください）"
        )
    if get_issue_state(repo, issue_number) != "OPEN":
        raise NotUntaggedError(f"{repo}#{issue_number} はクローズ済みのため、todoにできません")

    def add_and_notify(r: str, n: int, label: str) -> None:
        add_label(r, n, label)
        on_stage("add")

    transition_label(
        repo,
        issue_number,
        STATUS_TODO,
        get_labels=get_labels,
        add_label=add_and_notify,
        remove_label=remove_label,
    )


class NoLimitWaitError(RuntimeError):
    """自動再開を取り消そうとしたissueが、利用リミット待ちでない場合に送出する（issue #331）。"""


LIMIT_WAIT_CANCEL_COMMENT = (
    ":no_entry_sign: 利用リミット解除後の自動再開を取り消しました。"
    "判断待ちのまま、返信での指示を待ちます。"
)


def handle_cancel_limit_wait(
    issue: IssueSummary,
    *,
    post_comment: PostCommentFn,
    on_stage: OnStageFn = _noop_on_stage,
) -> None:
    """利用リミット待ちの自動再開を取り消す（issue #331）。

    取り消しコメントを投稿するだけで、ラベルは変えない（判断待ちのまま）。最新コメントが
    利用リミット待ちマーカーでなくなるため、`limit_watcher`の対象から外れる。投稿は
    `post_comment`が`BOT_COMMENT_MARKER`を付けるため、comment_watcherの再ディスパッチ
    対象にもならない。
    """
    if (
        issue.state != "OPEN"
        or STATUS_NEEDS_HUMAN_DECISION not in issue.labels
        or latest_limit_wait(issue) is None
    ):
        raise NoLimitWaitError(
            f"{issue.repo}#{issue.number} は自動再開を待っていないため、取り消せません"
        )
    post_comment(
        issue.repo, issue.number, f"{LIMIT_WAIT_CANCEL_COMMENT}\n\n{LIMIT_WAIT_CANCEL_MARKER}"
    )
    on_stage("comment")


class PrSelectionRequiredError(RuntimeError):
    """レビュー承認時、対応PRを一意に特定できずユーザーの選択が必要な場合に送出する（issue #206）。

    候補が2件以上ある場合に、誤ったPRを自動マージしないために使う。`candidates`は
    ダッシュボードの選択UIに返す現在の候補一覧。
    """

    def __init__(self, message: str, candidates: list[PrCandidate]) -> None:
        super().__init__(message)
        self.candidates = candidates


class InvalidPrSelectionError(ValueError):
    """承認リクエストの`prNumber`が現在の候補に含まれない場合に送出する（issue #206）。"""


@dataclass
class InstructResult:
    action: Action
    comment: str
    label: str | None
    dispatched: bool


@dataclass
class CreateIssueResult:
    issue_number: int
    dispatched: bool


def apply_instruction(
    repo: str,
    issue_number: int,
    message: str,
    *,
    get_labels: GetLabelsFn,
    add_label: AddLabelFn,
    remove_label: RemoveLabelFn,
    dispatch_queue: DispatchQueue,
    on_stage: OnStageFn = _noop_on_stage,
) -> str:
    """自由記述指示のラベル遷移ルールに従いラベルを更新し、ディスパッチキューに投入する。

    docs/basic-design.md 1章「自由記述指示によるラベル遷移ルール」に基づき、
    `approve`/`instruct`、および直接issueにコメントされた指示（comment_watcher）の
    双方から共通で呼び出される。
    """
    current_labels = get_labels(repo, issue_number)
    new_label = resolve_instruction_label(current_labels)
    transition_label(
        repo,
        issue_number,
        new_label,
        get_labels=get_labels,
        add_label=add_label,
        remove_label=remove_label,
    )
    on_stage("label")
    dispatch_queue.enqueue(repo, issue_number, message)
    on_stage("dispatch")
    return new_label


def handle_instruct(
    repo: str,
    issue_number: int,
    action: Action,
    message: str | None,
    *,
    get_labels: GetLabelsFn,
    add_label: AddLabelFn,
    remove_label: RemoveLabelFn,
    post_comment: PostCommentFn,
    dispatch_queue: DispatchQueue,
    list_linked_prs: ListLinkedPrsFn = gh_list_linked_prs,
    merge_pr: MergePrFn = gh_merge_pr,
    close_issue: CloseIssueFn = gh_close_issue,
    get_pr_branch: GetPrBranchFn = gh_get_pr_branch,
    delete_branch: DeleteBranchFn = gh_delete_branch,
    worktree_path: str | None = None,
    sync_worktree: SyncWorktreeFn = gh_sync_worktree,
    on_stage: OnStageFn = _noop_on_stage,
    pr_number: int | None = None,
    attachments: list[SavedAttachment] | None = None,
    post_comment_with_attachments: PostCommentWithAttachmentsFn | None = None,
) -> InstructResult:
    """`attachments`（issue #301）があれば、`gh issue comment --attach`で添付付きのコメントを
    投稿し、Agent Runnerへのメッセージ末尾にだけローカルパスを追記する。添付は`instruct`のみ。
    """
    if attachments and action != "instruct":
        raise ValueError("画像・動画の添付はinstructアクションでのみ指定できます")
    if action == "approve" and STATUS_IN_REVIEW in get_labels(repo, issue_number):
        # レビュー待ちの承認は「コメント投稿→ラベル遷移→ディスパッチ」経路には乗せず、
        # 紐づくPRのsquash mergeのみを行う（issue #58）。
        # PR本文の`Closes #`によるGitHubの自動クローズはデフォルトブランチへのマージ時
        # にしか発動せず、本プロジェクトのワークフロー（`develop`へマージ）では発動しないため
        # issueが開いたまま残っていた不具合が確認された。マージ成功後はここで明示的にissueを
        # クローズする。
        #
        # マージ対象は「issueをcloseする意図のOPEN PR」の候補（issue #206）から決める。
        # `pr_number`（ユーザーが選択したPR）が指定された場合は現在の候補に含まれるかを
        # 再検証し、含まれなければ拒否する（古い画面・なりすましからの誤マージ防止）。
        # 未指定で候補が一意に決まらない場合は、自動マージせずユーザーの選択を求める。
        candidates = list_linked_prs(repo, issue_number)
        if pr_number is not None:
            if pr_number not in {c.number for c in candidates}:
                raise InvalidPrSelectionError(
                    f"PR #{pr_number} は {repo}#{issue_number} の対応PR候補に含まれません"
                )
        elif not candidates:
            raise ReviewMergeError(f"{repo}#{issue_number} の対応PRが見つかりません")
        elif len(candidates) > 1:
            raise PrSelectionRequiredError(
                f"{repo}#{issue_number} の対応PR候補が複数あります。マージするPRを選択してください",
                candidates,
            )
        else:
            pr_number = candidates[0].number
        merge_pr(repo, pr_number)
        on_stage("merge")
        close_issue(repo, issue_number)
        on_stage("close")
        # ラベルもここで`status:closed`へ即時遷移させる。close_watcher.pyの背景ポーリング
        # （5分間隔）に委ねると、承認直後にserver.pyが行うStateStore同期更新（issue #70）の
        # 時点では`status:in-review`のままのため、aggregate()のreviews判定
        # （ラベルのみを見る）に引っかかり続け、カードが一覧からすぐ消えない不具合になる。
        transition_label(
            repo,
            issue_number,
            STATUS_CLOSED,
            get_labels=get_labels,
            add_label=add_label,
            remove_label=remove_label,
        )
        on_stage("label")
        # ブランチ削除はマージ・issueクローズの後始末に過ぎない（issue #72）。
        # ここで失敗（保護ブランチ設定・既に削除済み等）しても、本質的な処理である
        # マージ・issueクローズが既に成功している以上、承認自体は成功として扱う
        # （--delete-branchをマージと同一コマンドに含めた場合、ブランチ削除だけの失敗で
        # 例外が送出されclose_issueが実行されなくなる不具合の再発を避けるため、
        # あえて分離したステップにしている）。
        branch: str | None = None
        try:
            branch = get_pr_branch(repo, pr_number)
            delete_branch(repo, branch)
            on_stage("branch_delete")
        except subprocess.CalledProcessError as e:
            logger.warning(
                "%s#%s (PR #%s) のブランチ削除に失敗しました: %s",
                repo,
                issue_number,
                pr_number,
                format_process_error(e),
            )
            branch = None
            on_stage("branch_delete_skipped")

        # worktree同期はリモートブランチ削除の後始末に過ぎない（issue #80）。実行中の
        # Agent Runnerが同じプロジェクトの別issueで動いている場合、worktreeを横から
        # 書き換えるとそのセッションを破壊するおそれがあるためスキップする。
        if branch is not None and worktree_path is not None:
            if dispatch_queue.is_running(repo):
                logger.info(
                    "%s は実行中のためworktree同期をスキップしました（対象ブランチ: %s）",
                    repo,
                    branch,
                )
                on_stage("worktree_sync_skipped")
            else:
                sync_worktree(worktree_path, branch)
                on_stage("worktree_sync")
        else:
            on_stage("worktree_sync_skipped")
        return InstructResult(action="approve", comment="", label=None, dispatched=False)

    if action == "approve":
        comment = message or load_prompt_text(APPROVE_DEFAULT_MESSAGE_SPEC)
    elif action == "instruct":
        if not message and not attachments:
            raise ValueError("instructアクションにはmessageが必須です")
        comment = message or ""
    else:
        raise ValueError(f"不明なaction: {action}")

    if attachments:
        if post_comment_with_attachments is None:
            raise ValueError("post_comment_with_attachmentsが必要です")
        post_comment_with_attachments(
            repo, issue_number, comment, [str(a.path) for a in attachments]
        )
    else:
        post_comment(repo, issue_number, comment)
    on_stage("comment")

    label = apply_instruction(
        repo,
        issue_number,
        append_attachment_paths(comment, attachments or []),
        get_labels=get_labels,
        add_label=add_label,
        remove_label=remove_label,
        dispatch_queue=dispatch_queue,
        on_stage=on_stage,
    )
    return InstructResult(action=action, comment=comment, label=label, dispatched=True)


def handle_create_issue(
    repo: str,
    title: str,
    prompt: str,
    dispatch: Dispatch,
    *,
    create_issue: CreateIssueFn,
    get_labels: GetLabelsFn,
    add_label: AddLabelFn,
    remove_label: RemoveLabelFn,
    dispatch_queue: DispatchQueue,
    on_stage: OnStageFn = _noop_on_stage,
    existing_issue_number: int | None = None,
    update_issue: UpdateIssueFn | None = None,
    attachments: list[SavedAttachment] | None = None,
    create_issue_with_attachments: CreateIssueWithAttachmentsFn | None = None,
    post_comment_with_attachments: PostCommentWithAttachmentsFn | None = None,
) -> CreateIssueResult:
    """issueを作成（または既存inbox項目を昇格）して`status:todo`にし、必要ならディスパッチする。

    `existing_issue_number`を指定した場合（issue #288）は新規作成せず、そのinbox項目の
    タイトル・本文を更新し、`inbox`ラベルを外して`status:todo`を付与する（重複issueを
    作らない）。ラベル操作は現在のラベルを取得して差分のみ適用する（冪等）。

    `attachments`（issue #301）があれば、`create_issue_with_attachments`（`gh issue create
    --attach`）でissue本文に直接添付する。それが無い（ghの`issue create`が`--attach`に未対応）
    場合や、inbox項目の昇格では、issueを作成・更新したあと、ディスパッチの前に添付付きの
    コメントを1件投稿する。今すぐ着手する場合は、Agent Runnerへのメッセージ末尾にだけ
    ローカルパスを追記する。
    """
    if dispatch not in ("immediate", "queued"):
        raise ValueError(f"不明なdispatch: {dispatch}")
    paths = [str(a.path) for a in attachments or []]
    if paths and post_comment_with_attachments is None:
        raise ValueError("post_comment_with_attachmentsが必要です")

    if existing_issue_number is not None:
        if update_issue is None:
            raise ValueError("update_issueが必要です")
        issue_number = existing_issue_number
        if INBOX_LABEL not in get_labels(repo, issue_number):
            raise ValueError(f"{repo}#{issue_number} はinbox項目ではありません")
        update_issue(repo, issue_number, title, prompt)
        if paths:
            post_comment_with_attachments(repo, issue_number, "", paths)  # type: ignore[misc]
        on_stage("issue")
        remove_label(repo, issue_number, INBOX_LABEL)
    elif paths and create_issue_with_attachments is not None:
        issue_number = create_issue_with_attachments(repo, title, prompt, paths)
        on_stage("issue")
    else:
        issue_number = create_issue(repo, title, prompt)
        if paths:
            post_comment_with_attachments(repo, issue_number, "", paths)  # type: ignore[misc]
        on_stage("issue")
    add_label(repo, issue_number, STATUS_TODO)
    on_stage("label")

    if dispatch == "queued":
        return CreateIssueResult(issue_number=issue_number, dispatched=False)

    transition_label(
        repo,
        issue_number,
        STATUS_IN_PROGRESS,
        get_labels=get_labels,
        add_label=add_label,
        remove_label=remove_label,
    )
    dispatch_queue.enqueue(repo, issue_number, append_attachment_paths(prompt, attachments or []))
    on_stage("dispatch")
    return CreateIssueResult(issue_number=issue_number, dispatched=True)
