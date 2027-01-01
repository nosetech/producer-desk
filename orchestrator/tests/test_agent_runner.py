"""orchestrator.agent_runner の単体テスト。

docs/basic-design.md 3章（Agent Runner連携設計）の起動パラメータ・ログ収集・
異常終了時の扱いを、フェイクのPopen/gh呼び出しで検証する。

issue #49: `claude -p`の出力形式を`--output-format json`（完了後に一括取得）
から`--output-format stream-json --verbose`（NDJSONを逐次出力）へ変更したため、
`subprocess.run`を模倣する`FakeRun`ではなく、行イテレータを持つ
`subprocess.Popen`を模倣する`FakePopen`/`FakePopenFactory`でテストする。
"""

from __future__ import annotations

import io
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from orchestrator import agent_runner
from orchestrator.agent_runner import build_claude_command, cleanup_old_agent_logs, run_agent_runner
from orchestrator.config import EXECUTION_MODE_LITELLM_PROXY, Project
from orchestrator.github_client import BOT_COMMENT_MARKER
from orchestrator.labels import (
    STATUS_IN_PROGRESS,
    STATUS_IN_REVIEW,
    STATUS_NEEDS_HUMAN_DECISION,
    STATUS_TODO,
)
from orchestrator.litellm_model_config import SessionGuardSettings
from orchestrator.session_store import SessionState
from orchestrator.usage_store import LocalLlmUsageReport, UsageRecord

# UTCの01:02:03はJSTで同日10:02:03になる（ログファイル名がJST基準である
# ことをtest_run_agent_runner_writes_log_file_incrementally_with_issue_number_and_output
# で確認するため、日付が変わらない時刻を選んでいる）。
FIXED_NOW = lambda: datetime(2026, 8, 4, 1, 2, 3, tzinfo=UTC)  # noqa: E731
FIXED_UUID = lambda: "11111111-1111-1111-1111-111111111111"  # noqa: E731


def result_line(payload: dict) -> str:
    """NDJSON出力中の`"type":"result"`イベント1行分を組み立てる。"""
    return json.dumps({"type": "result", **payload}) + "\n"


class FakeLabels:
    def __init__(self, initial: set[str]) -> None:
        self.labels = set(initial)

    def get_labels(self, repo: str, issue_number: int) -> set[str]:
        return set(self.labels)

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.labels.add(label)

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.labels.discard(label)


class FakeComments:
    def __init__(self) -> None:
        self.posted: list[tuple[str, int, str]] = []

    def post_comment(self, repo: str, issue_number: int, body: str) -> None:
        self.posted.append((repo, issue_number, body))


class FakeStdin(io.StringIO):
    """`close()`後も書き込み内容を参照できる標準入力。"""

    def close(self) -> None:
        self.written = self.getvalue()
        super().close()


class FakePopen:
    """`subprocess.Popen`の必要最小限（`stdin`・`stdout`の行イテレータ・`wait()`）を模倣する。"""

    def __init__(self, lines: list[str], returncode: int = 0) -> None:
        self.stdin = FakeStdin()
        self.stdout = iter(lines)
        self._returncode = returncode

    def wait(self) -> int:
        return self._returncode


class FakePopenFactory:
    def __init__(self, lines: list[str] | None = None, returncode: int = 0) -> None:
        self.lines = lines if lines is not None else []
        self.returncode = returncode
        self.calls: list[dict] = []
        self.processes: list[FakePopen] = []

    def __call__(self, cmd: list[str], **kwargs: object) -> FakePopen:
        self.calls.append({"cmd": cmd, **kwargs})
        process = FakePopen(self.lines, self.returncode)
        self.processes.append(process)
        return process


class FakePersistSessionState:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, SessionState]] = []

    def __call__(self, repo: str, issue_number: int, state: SessionState) -> None:
        self.calls.append((repo, issue_number, state))


class FakeClearSessionState:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def __call__(self, repo: str, issue_number: int) -> None:
        self.calls.append((repo, issue_number))


class FakeGetSessionState:
    def __init__(self, sessions: dict[tuple[str, int], SessionState | str] | None = None) -> None:
        self.sessions = {
            key: (value if isinstance(value, SessionState) else SessionState(value, 0))
            for key, value in (sessions or {}).items()
        }

    def __call__(self, repo: str, issue_number: int) -> SessionState | None:
        return self.sessions.get((repo, issue_number))


class FakeRecordUsage:
    def __init__(self) -> None:
        self.calls: list[list[UsageRecord]] = []

    def __call__(self, records: list[UsageRecord], **kwargs: object) -> None:
        self.calls.append(list(records))


class FakeRecordLocalLlmUsageReport:
    def __init__(self) -> None:
        self.calls: list[LocalLlmUsageReport] = []

    def __call__(self, report: LocalLlmUsageReport, **kwargs: object) -> None:
        self.calls.append(report)


class FakeResolvePrNumber:
    def __init__(self, pr_number: int | None) -> None:
        self.pr_number = pr_number
        self.calls: list[tuple[str, int]] = []

    def __call__(self, repo: str, issue_number: int) -> int | None:
        self.calls.append((repo, issue_number))
        return self.pr_number


class FakeGetCurrentBranch:
    def __init__(self, branch: str) -> None:
        self.branch = branch
        self.calls: list[str] = []

    def __call__(self, worktree_path: str) -> str:
        self.calls.append(worktree_path)
        return self.branch


class FakeFindOpenPrByBranch:
    def __init__(self, pr: dict | None) -> None:
        self.pr = pr
        self.calls: list[tuple[str, str]] = []

    def __call__(self, repo: str, branch: str) -> dict | None:
        self.calls.append((repo, branch))
        return self.pr


class FakeAppendPrIssueReference:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, int, str]] = []

    def __call__(self, repo: str, pr_number: int, issue_number: int, existing_body: str) -> None:
        self.calls.append((repo, pr_number, issue_number, existing_body))


def test_build_claude_command_new_session_uses_session_id_flag() -> None:
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    assert command == [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--dangerously-skip-permissions",
        "--chrome",
        "--append-system-prompt",
        command[8],
        "--session-id",
        "new-id",
    ]


def test_build_claude_command_resume_uses_resume_flag() -> None:
    command = build_claude_command(
        session_id="existing-id", resume=True, repo="nosetech/project-a", issue_number=12
    )

    assert command == [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--dangerously-skip-permissions",
        "--chrome",
        "--append-system-prompt",
        command[8],
        "--resume",
        "existing-id",
    ]


def test_build_claude_command_appends_label_self_management_instruction() -> None:
    """issue #33の再発防止テスト。

    PR作成後にstatus:in-reviewへ自己付与するようAgent Runnerに指示されていな
    かったため、issueがstatus:in-progressのまま宙に浮いた。system promptで
    毎回明示的に指示することを確認する。
    """
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    flag_index = command.index("--append-system-prompt")
    instruction = command[flag_index + 1]

    assert "nosetech/project-a#12" in instruction
    assert STATUS_IN_REVIEW in instruction
    assert STATUS_NEEDS_HUMAN_DECISION in instruction
    assert STATUS_IN_PROGRESS in instruction
    assert "gh issue edit 12 --repo nosetech/project-a" in instruction


def test_build_claude_command_instructs_ci_wait_marker_instead_of_sleep_polling() -> None:
    """issue #173の再発防止テスト。

    issue #152/#153が指示していた「sleepを挟んだポーリング」は、Bashツールの長時間
    sleepチェーン検知でブロックされ実行不能だった。system promptがsleepポーリングを
    指示せず、代わりにCI待機マーカー（`agent_runner.CI_WAIT_MARKER_PREFIX`）の埋め込み
    を指示していることを確認する。
    """
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    flag_index = command.index("--append-system-prompt")
    instruction = command[flag_index + 1]

    assert agent_runner.CI_WAIT_MARKER_PREFIX in instruction
    assert "sleepを挟んだポーリングでの待機は行わないで" in instruction


def test_build_claude_command_appends_comment_marker_instruction() -> None:
    """issue #43の再発防止テスト。

    Agent Runnerが`gh issue comment`等でissueに直接コメント投稿する際、
    `BOT_COMMENT_MARKER`を付与し忘れるとcomment_watcherが自分自身の投稿を
    人間からの新規指示と誤検知し、無限に再ディスパッチしてしまう。system
    promptで毎回マーカー付与を明示的に指示することを確認する。
    """
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    flag_index = command.index("--append-system-prompt")
    instruction = command[flag_index + 1]

    assert BOT_COMMENT_MARKER in instruction


def test_build_claude_command_instructs_not_to_duplicate_completion_report() -> None:
    """issue #84の再発防止テスト。

    セッション終了時の最終応答は`run_agent_runner`がオーケストレータ側で
    無条件に「Agent Runner実行結果:」としてissueコメント投稿するため、AI
    自身が対応完了時に重ねて完了報告コメントを投稿するとほぼ同内容のコメン
    トが2つ連続で並んでしまう（issue #80・#70・#77で確認）。system promptで
    その旨と、能動的投稿を限定すべき場面を明示的に指示することを確認する。
    """
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    flag_index = command.index("--append-system-prompt")
    instruction = command[flag_index + 1]

    assert "Agent Runner実行結果:" in instruction
    assert "重ねて完了報告コメントとして投稿する必要はありません" in instruction


def test_build_claude_command_enables_chrome_integration() -> None:
    """issue #33の再発防止テスト（続報）。

    プロジェクト側のCLAUDE.md等でブラウザ操作ツールの利用を指示しても、
    `-p`（非対話モード）ではClaude in Chrome連携がデフォルト無効なため実際には使えなかった。
    `--chrome`で明示的に有効化する。
    """
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    assert "--chrome" in command


def test_build_claude_command_appends_pr_instruction() -> None:
    """issue #82の再発防止テスト。

    PR本文で`issue #77で報告された...`のように issue番号の直後に区切り文字なく
    日本語が続く記法だと、GitHubの自動リンク解析がissue参照として認識せず
    cross-referenceイベントが生成されず、レビュー承認時にPRを解決できなかった。
    `Closes #<issue番号>`を独立行として書くようsystem promptで明示することを
    確認する。
    """
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    flag_index = command.index("--append-system-prompt")
    instruction = command[flag_index + 1]

    assert "Closes #<issue番号>" in instruction
    assert "issue #82" in instruction


def test_build_claude_command_instructs_human_readable_final_message() -> None:
    """issue #164の再発防止テスト。

    セッション終了時の最終応答が無編集でissueコメントに投稿されることを踏まえ、
    needs-human-decision時は「何について・なぜ判断が必要か」「人間が具体的に
    何をすればよいか」を明記し、Monitor/ScheduleWakeup等の内部ツール名や
    ポーリング方式といった実装詳細を人間向け報告に含めないよう指示することを
    確認する（issue #161で、内部的なツール運用の独り言がそのまま投稿された）。
    """
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    flag_index = command.index("--append-system-prompt")
    instruction = command[flag_index + 1]

    assert "ユーザーが具体的に何をすればよいか" in instruction
    assert "Monitor" in instruction
    assert "ScheduleWakeup" in instruction
    assert "実装詳細はユーザー向け報告に含めないでください" in instruction


def test_build_claude_command_instructs_decision_points_section() -> None:
    """issue #234: 判断事項セクションの固定書式がAIへの指示に含まれること。

    ダッシュボード（dashboard/src/lib/comment.ts）が同じ見出し文言でパースするため、
    見出し文言が変わると返信UIの判断事項表示が壊れる。
    """
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    flag_index = command.index("--append-system-prompt")
    instruction = command[flag_index + 1]

    assert "**判断が必要な事項**" in instruction
    assert "1. 〇〇をA案／B案のどちらで進めるか" in instruction
    assert "判断が不要な場合はこのセクションを出さない" in instruction


def test_build_claude_command_instructs_work_report_section() -> None:
    """issue #324: レビュー待ちで出力させる作業結果セクションの固定書式が指示に含まれること。

    ダッシュボード（dashboard/src/lib/comment.ts の extractWorkReport）が同じ
    見出し文言・行書式でパースするため、変わるとレビュー待ちカードの表示が壊れる。
    """
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    flag_index = command.index("--append-system-prompt")
    instruction = command[flag_index + 1]

    assert "**作業結果**" in instruction
    assert "- CI: 完了" in instruction
    assert "`未設定`" in instruction
    assert "- レビュー: 指摘3件（対応済2件・未対応1件）" in instruction
    assert "`未実施`" in instruction
    assert "未対応の指摘がある場合は、その理由" in instruction


def test_build_claude_command_instructs_ci_presence_judged_by_workflows() -> None:
    """issue #350: CIの有無をチェック件数ではなくワークフロー定義で判断させること。

    PR作成直後はCIが未開始でチェックが0件になるため、それだけで`未設定`と書いたり、
    CI結果を確認しないままstatus:in-reviewへ遷移したりしないよう指示する。
    """
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    flag_index = command.index("--append-system-prompt")
    instruction = command[flag_index + 1]

    assert "`.github/workflows/`のワークフロー定義" in instruction
    assert "0件であることだけを理由に`未設定`と書かないでください" in instruction
    assert "CI結果が出ていない間はstatus:in-reviewに遷移せず" in instruction
    assert "ci-waitマーカー" in instruction
    assert "推測で`完了`・`未設定`と書かないでください" in instruction
    # チェック0件のままci-waitを繰り返す無限再開を防ぐ（ci_watcherは0件を完了扱いする）
    assert "再度ci-waitマーカーを出さないでください" in instruction
    # 書式（ダッシュボードのパース対象）は変えない
    assert "  **作業結果**\n  - CI: 完了\n" in instruction


def test_build_claude_command_uses_stream_json_output_format() -> None:
    """issue #49の再発防止テスト。

    実行時間の長いタスクで完了までログが一切伸びない問題への対応として、
    `--output-format json`（完了後に一括出力）ではなく`--output-format
    stream-json --verbose`（NDJSONを逐次出力）を使うことを確認する。
    """
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    output_format_index = command.index("--output-format")
    assert command[output_format_index + 1] == "stream-json"
    assert "--verbose" in command
    assert "json" not in command


def test_run_agent_runner_missing_worktree_fails_without_running_subprocess(tmp_path: Path) -> None:
    project = Project(repo="nosetech/project-a", worktree_path=str(tmp_path / "does-not-exist"))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory()
    get_session = FakeGetSessionState()

    result = run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
    )

    assert result.success is False
    assert result.exit_code == -1
    assert popen.calls == []
    assert labels.labels == {STATUS_NEEDS_HUMAN_DECISION}
    assert len(comments.posted) == 1
    assert "worktreeが見つかりません" in comments.posted[0][2]
    assert result.log_path.exists()
    assert "worktreeが見つかりません" in result.log_path.read_text(encoding="utf-8")


def test_run_agent_runner_first_dispatch_generates_and_persists_session_id(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "実装しました"})], returncode=0)
    get_session = FakeGetSessionState()
    persist = FakePersistSessionState()

    result = run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=persist,
        now=FIXED_NOW,
        new_uuid=FIXED_UUID,
    )

    assert result.session_id == FIXED_UUID()
    assert "--session-id" in popen.calls[0]["cmd"]
    assert "--resume" not in popen.calls[0]["cmd"]
    assert popen.calls[0]["cwd"] == str(worktree)
    assert persist.calls == [("nosetech/project-a", 1, SessionState(FIXED_UUID(), 1))]
    assert result.success is True
    assert comments.posted == [("nosetech/project-a", 1, "Agent Runner実行結果:\n実装しました")]


def test_resolve_ollama_bench_path_prefers_console_script_next_to_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """issue #107の再発防止テスト。

    `ollama-bench`はオーケストレータ自身のvenvにのみインストールされたコンソール
    スクリプトだが、`claude -p`は別プロジェクトのworktreeをcwdに起動される。バレの
    コマンド名のままではPATH解決できずcommand-not-foundで失敗し利用量が記録され
    ない。`sys.executable`と同じディレクトリに`ollama-bench`が実在する場合、その
    絶対パスをそのまま返すことを確認する（`.resolve()`でsymlinkを辿ると、Homebrew
    管理の実体側ディレクトリを指してしまい存在しなくなるため使わない）。
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "ollama-bench").write_text("#!/bin/sh\n")
    monkeypatch.setattr(agent_runner.sys, "executable", str(bin_dir / "python"))

    assert agent_runner._resolve_ollama_bench_path() == str(bin_dir / "ollama-bench")


def test_resolve_ollama_bench_path_falls_back_to_which(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sys.executable`の隣に無い場合、PATH上の`ollama-bench`（`shutil.which`）を使う。"""
    monkeypatch.setattr(agent_runner.sys, "executable", str(tmp_path / "no-such-dir" / "python"))
    monkeypatch.setattr(agent_runner.shutil, "which", lambda name: "/usr/local/bin/ollama-bench")

    assert agent_runner._resolve_ollama_bench_path() == "/usr/local/bin/ollama-bench"


def test_resolve_ollama_bench_path_falls_back_to_bare_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """どちらでも見つからない場合はバレのコマンド名にフォールバックする。"""
    monkeypatch.setattr(agent_runner.sys, "executable", str(tmp_path / "no-such-dir" / "python"))
    monkeypatch.setattr(agent_runner.shutil, "which", lambda name: None)

    assert agent_runner._resolve_ollama_bench_path() == "ollama-bench"


@pytest.mark.parametrize(
    "message", ["- iOS/Safariでは動作しました", "--help me", "通常のメッセージ"]
)
def test_run_agent_runner_passes_message_via_stdin_not_command_args(
    tmp_path: Path, message: str
) -> None:
    """issue #222の再発防止テスト。

    先頭が`-`/`--`の指示を位置引数で渡すと`claude`CLIがオプションと解釈し
    `unknown option`で起動に失敗する。メッセージはコマンド引数に含めず標準入力で渡す。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "ok"})], returncode=0)

    run_agent_runner(
        project,
        1,
        message,
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=FakeGetSessionState(),
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        new_uuid=FIXED_UUID,
    )

    assert message not in popen.calls[0]["cmd"]
    assert popen.calls[0]["stdin"] == subprocess.PIPE
    assert popen.processes[0].stdin.written == message
    assert popen.processes[0].stdin.closed


def test_run_agent_runner_passes_resolved_ollama_bench_path_via_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """issue #107の再発防止テスト。

    system prompt本文に解決済みの絶対パスを埋め込み複数のBashツール呼び出しに
    またがって書き写させる方式は、長いパスの写し間違いによる「command not
    found」を誘発しやすい。代わりに`$OLLAMA_BENCH_PATH`環境変数として子プロ
    セスに渡し、Agent Runnerには短い参照だけを使わせることを確認する。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "実装しました"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})
    monkeypatch.setattr(
        agent_runner,
        "_resolve_ollama_bench_path",
        lambda: "/opt/orchestrator/.venv/bin/ollama-bench",
    )

    run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
    )

    call_kwargs = popen.calls[0]
    assert call_kwargs["env"]["OLLAMA_BENCH_PATH"] == "/opt/orchestrator/.venv/bin/ollama-bench"
    # オーケストレータ自身のPATH等、既存の環境変数はそのまま引き継がれる。
    assert call_kwargs["env"]["PATH"] == os.environ["PATH"]


def test_run_agent_runner_passes_claude_code_artifact_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """issue #292: 子プロセスの環境に`CLAUDE_CODE_ARTIFACT=1`が渡り、親の
    `CLAUDE_CODE_DISABLE_ARTIFACT`は引き継がれない。`OLLAMA_BENCH_PATH`も維持される。"""
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_ARTIFACT", "1")
    monkeypatch.setenv("CLAUDE_CODE_ARTIFACT", "0")
    monkeypatch.setattr(agent_runner, "_resolve_ollama_bench_path", lambda: "/x/ollama-bench")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "ok"})], returncode=0)

    run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=FakeGetSessionState({("nosetech/project-a", 1): "existing-id"}),
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
    )

    env = popen.calls[0]["env"]
    assert env["CLAUDE_CODE_ARTIFACT"] == "1"
    assert "CLAUDE_CODE_DISABLE_ARTIFACT" not in env
    assert env["OLLAMA_BENCH_PATH"] == "/x/ollama-bench"


def test_resolve_ollama_bench_path_logs_warning_when_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """`sys.executable`隣接・PATHのいずれでも見つからない場合、診断用の警告ログを残す。

    サイレントにバレのコマンド名へフォールバックすると、`$OLLAMA_BENCH_PATH`が
    PATH解決できず利用量が記録されない不具合が再発しても運用側から検知できない。
    """
    monkeypatch.setattr(agent_runner.sys, "executable", str(tmp_path / "no-such-dir" / "python"))
    monkeypatch.setattr(agent_runner.shutil, "which", lambda name: None)

    with caplog.at_level("WARNING", logger="orchestrator.agent_runner"):
        result = agent_runner._resolve_ollama_bench_path()

    assert result == "ollama-bench"
    assert any("ollama-bench" in record.message for record in caplog.records)


def test_run_agent_runner_resumes_existing_session_and_increments_turn_count(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "続きをやりました"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 2): SessionState("existing-id", 3)})
    persist = FakePersistSessionState()

    result = run_agent_runner(
        project,
        2,
        "続けて",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=persist,
        now=FIXED_NOW,
    )

    assert result.session_id == "existing-id"
    assert "--resume" in popen.calls[0]["cmd"]
    assert "--session-id" not in popen.calls[0]["cmd"]
    # issue #189: ターン数上限判定のため、resume時もターン数を+1して保存する。
    assert persist.calls == [("nosetech/project-a", 2, SessionState("existing-id", 4))]


def test_run_agent_runner_uses_independent_sessions_per_issue(tmp_path: Path) -> None:
    """issue #32の再発防止テスト。

    セッションがプロジェクト単位で1つだけだと、あるissueが判断待ちで止まって
    いる間に別issueが同じセッションで進行し、後から前者をresumeした際に後者
    issueの文脈を引きずってしまう。issue番号ごとに独立したセッションを解決
    することを確認する。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "ok"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 38): "session-for-38"})
    persist = FakePersistSessionState()

    run_agent_runner(
        project,
        32,
        "作業を再開してください",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=persist,
        now=FIXED_NOW,
        new_uuid=FIXED_UUID,
    )

    # issue #38用のセッションではなく、issue #32用に新規セッションが作られる
    assert "--session-id" in popen.calls[0]["cmd"]
    assert "--resume" not in popen.calls[0]["cmd"]
    assert "session-for-38" not in popen.calls[0]["cmd"]
    assert persist.calls == [("nosetech/project-a", 32, SessionState(FIXED_UUID(), 1))]


def test_run_agent_runner_success_falls_back_when_stdout_is_not_json(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=["not json\n"], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})

    run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
    )

    assert "実行結果の要約を取得できませんでした" in comments.posted[0][2]


def test_run_agent_runner_failure_posts_error_comment_and_transitions_to_needs_human_decision(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=["boom\n"], returncode=1)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})

    result = run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
    )

    assert result.success is False
    assert result.exit_code == 1
    assert labels.labels == {STATUS_NEEDS_HUMAN_DECISION}
    assert "異常終了" in comments.posted[0][2]
    assert "1" in comments.posted[0][2]


def test_run_agent_runner_failure_on_api_limit_posts_limit_message_without_log_path(
    tmp_path: Path,
) -> None:
    """issue #146: 429到達時は、ログパス提示ではなくリミット到達の旨と

    解除予定時刻を含むメッセージを投稿することを確認する。ラベル遷移
    （needs-human-decisionへの遷移）自体は従来通り。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    payload_line = result_line(
        {
            "is_error": True,
            "api_error_status": 429,
            "result": "You've hit your session limit · resets 1pm (Asia/Tokyo)",
        }
    )
    popen = FakePopenFactory(lines=[payload_line], returncode=1)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})

    result = run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        record_usage_fn=FakeRecordUsage(),
        now=FIXED_NOW,
    )

    assert result.success is False
    assert labels.labels == {STATUS_NEEDS_HUMAN_DECISION}
    posted_comment = comments.posted[0][2]
    assert "API利用リミット" in posted_comment
    assert "resets 1pm (Asia/Tokyo)" in posted_comment
    assert "ログ:" not in posted_comment
    assert "異常終了" not in posted_comment


def test_run_agent_runner_failure_on_non_429_error_keeps_log_path_message(
    tmp_path: Path,
) -> None:
    """issue #146: 429以外のAPIエラー（is_error=Trueだが別ステータス）では、

    デバッグに必要なため従来通りログパスを含むメッセージを投稿することを確認する。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    payload_line = result_line(
        {
            "is_error": True,
            "api_error_status": 500,
            "result": "internal server error",
        }
    )
    popen = FakePopenFactory(lines=[payload_line], returncode=1)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})

    result = run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        record_usage_fn=FakeRecordUsage(),
        now=FIXED_NOW,
    )

    assert result.success is False
    posted_comment = comments.posted[0][2]
    assert "異常終了" in posted_comment
    assert "ログ:" in posted_comment


def test_run_agent_runner_failure_on_api_limit_without_result_text_keeps_log_path_message(
    tmp_path: Path,
) -> None:
    """issue #146: 429到達時でも`result`が空/非文字列で解除予定時刻等の

    情報が一切得られない場合は、情報量ゼロのメッセージにするより従来通り
    ログパスを含むメッセージにフォールバックすることを確認する。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    payload_line = result_line(
        {
            "is_error": True,
            "api_error_status": 429,
        }
    )
    popen = FakePopenFactory(lines=[payload_line], returncode=1)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})

    result = run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        record_usage_fn=FakeRecordUsage(),
        now=FIXED_NOW,
    )

    assert result.success is False
    posted_comment = comments.posted[0][2]
    assert "異常終了" in posted_comment
    assert "ログ:" in posted_comment


def test_run_agent_runner_success_without_label_self_transition_falls_back_to_needs_human_decision(
    tmp_path: Path,
) -> None:
    """issue #78の再発防止テスト。

    プロセスは正常終了（exit 0）したが、Agent Runnerがラベルの自己遷移
    （AGENT_RUNNER_LABEL_INSTRUCTION）を怠り status:in-progress のまま
    変化しなかった場合、オーケストレータ側の決定的フォールバックで
    needs-human-decision へ強制的に遷移させることを確認する（issue #70で
    実際に発生した「判断待ちが宙に浮く」不具合の再発防止）。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_IN_PROGRESS})
    comments = FakeComments()
    popen = FakePopenFactory(
        lines=[result_line({"result": "このままpushしてPRを作成してよろしいですか？"})],
        returncode=0,
    )
    get_session = FakeGetSessionState({("nosetech/project-a", 70): "existing-id"})

    result = run_agent_runner(
        project,
        70,
        "作業を進めてください",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        get_current_branch_fn=FakeGetCurrentBranch("feature/70-x"),
        find_open_pr_by_branch_fn=FakeFindOpenPrByBranch(None),
    )

    assert result.success is True
    assert labels.labels == {STATUS_NEEDS_HUMAN_DECISION}


def test_run_agent_runner_in_progress_with_open_pr_falls_back_to_in_review(
    tmp_path: Path,
) -> None:
    """issue #274: 既存PRへの追加pushだけで終えて自己遷移を怠った場合はレビュー待ちへ遷移する。"""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_IN_PROGRESS})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "追加pushしました"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 254): "existing-id"})
    append_fn = FakeAppendPrIssueReference()

    result = run_agent_runner(
        project,
        254,
        "dist/も修正してください",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        resolve_pr_number_fn=FakeResolvePrNumber(None),
        get_current_branch_fn=FakeGetCurrentBranch("feature/254-x"),
        find_open_pr_by_branch_fn=FakeFindOpenPrByBranch({"number": 255, "body": "本文"}),
        append_pr_issue_reference_fn=append_fn,
    )

    assert result.success is True
    assert labels.labels == {STATUS_IN_REVIEW}
    assert append_fn.calls == [("nosetech/project-a", 255, 254, "本文")]


def test_run_agent_runner_in_progress_with_open_pr_and_ci_wait_marker_stays_in_progress(
    tmp_path: Path,
) -> None:
    """issue #274: CI待ちマーカーがある場合はオープンPRがあってもin-progressを維持する。"""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_IN_PROGRESS})
    comments = FakeComments()
    result_text = f'CI待ち\n\n{agent_runner.CI_WAIT_MARKER_PREFIX}\n{{"pr_number": 255}}\n-->'
    popen = FakePopenFactory(lines=[result_line({"result": result_text})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 254): "existing-id"})

    run_agent_runner(
        project,
        254,
        "作業を進めてください",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        get_current_branch_fn=FakeGetCurrentBranch("feature/254-x"),
        find_open_pr_by_branch_fn=FakeFindOpenPrByBranch({"number": 255, "body": ""}),
    )

    assert labels.labels == {STATUS_IN_PROGRESS}


def test_run_agent_runner_success_with_ci_wait_marker_skips_forced_fallback(
    tmp_path: Path,
) -> None:
    """issue #173の再発防止テスト。

    CI完了待ちのため意図的にstatus:in-progressのまま正常終了した場合
    （最終応答にCI_WAIT_MARKER_PREFIXマーカーが含まれる場合）は、issue #78由来の
    強制needs-human-decisionフォールバックをスキップし、status:in-progressを
    維持することを確認する。CI完了の検知・自動再開はorchestrator.ci_watcherに
    委ねる設計のため、ここではラベルが変化しないことのみを検証する。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_IN_PROGRESS})
    comments = FakeComments()
    result_text = (
        "CIの完了を待っています。\n\n"
        f'{agent_runner.CI_WAIT_MARKER_PREFIX}\n{{"pr_number": 172}}\n-->'
    )
    popen = FakePopenFactory(lines=[result_line({"result": result_text})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 173): "existing-id"})

    result = run_agent_runner(
        project,
        173,
        "作業を進めてください",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
    )

    assert result.success is True
    assert labels.labels == {STATUS_IN_PROGRESS}


def test_run_agent_runner_success_with_self_transition_does_not_double_transition(
    tmp_path: Path,
) -> None:
    """Agent Runnerが自らstatus:in-reviewへ正しく自己遷移済みの場合、

    オーケストレータ側のフォールバックが余計な二重遷移を起こさないことを
    確認する（issue #78）。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_IN_REVIEW})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "PRを作成しました"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 71): "existing-id"})

    result = run_agent_runner(
        project,
        71,
        "作業を進めてください",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        resolve_pr_number_fn=FakeResolvePrNumber(81),
    )

    assert result.success is True
    assert labels.labels == {STATUS_IN_REVIEW}


def test_run_agent_runner_status_in_review_with_resolvable_pr_skips_pr_reference_fallback(
    tmp_path: Path,
) -> None:
    """issue #144の再発防止テスト（正常ケース）。

    status:in-reviewに到達しており`resolve_pr_number`が通常どおりPRを解決できる
    場合、ブランチ検索・PR本文追記のフォールバック処理は呼ばれないことを確認する。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_IN_REVIEW})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "PRを作成しました"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 71): "existing-id"})
    resolve_pr_number_fn = FakeResolvePrNumber(81)
    get_current_branch_fn = FakeGetCurrentBranch("feature/71-something")
    find_open_pr_by_branch_fn = FakeFindOpenPrByBranch(None)
    append_pr_issue_reference_fn = FakeAppendPrIssueReference()

    result = run_agent_runner(
        project,
        71,
        "作業を進めてください",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        resolve_pr_number_fn=resolve_pr_number_fn,
        get_current_branch_fn=get_current_branch_fn,
        find_open_pr_by_branch_fn=find_open_pr_by_branch_fn,
        append_pr_issue_reference_fn=append_pr_issue_reference_fn,
    )

    assert result.success is True
    assert resolve_pr_number_fn.calls == [("nosetech/project-a", 71)]
    assert get_current_branch_fn.calls == []
    assert find_open_pr_by_branch_fn.calls == []
    assert append_pr_issue_reference_fn.calls == []


def test_run_agent_runner_status_in_review_without_resolvable_pr_appends_issue_reference(
    tmp_path: Path,
) -> None:
    """issue #144の再発防止テスト（issue #136 / PR #143で実際に発生したケース）。

    PR本文にissue参照が一切含まれず`resolve_pr_number`が解決できない場合でも、
    worktreeのカレントブランチをheadとするOPEN PRが一意に見つかれば、その本文へ
    `Closes #<issue番号>`を追記して解決できる状態にすることを確認する。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_IN_REVIEW})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "PRを作成しました"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 136): "existing-id"})
    resolve_pr_number_fn = FakeResolvePrNumber(None)
    get_current_branch_fn = FakeGetCurrentBranch("feature/136-usage-panel-empty-state")
    find_open_pr_by_branch_fn = FakeFindOpenPrByBranch(
        {"number": 143, "body": "利用量パネルに空状態UIを追加しました。"}
    )
    append_pr_issue_reference_fn = FakeAppendPrIssueReference()

    result = run_agent_runner(
        project,
        136,
        "作業を進めてください",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        resolve_pr_number_fn=resolve_pr_number_fn,
        get_current_branch_fn=get_current_branch_fn,
        find_open_pr_by_branch_fn=find_open_pr_by_branch_fn,
        append_pr_issue_reference_fn=append_pr_issue_reference_fn,
    )

    assert result.success is True
    assert get_current_branch_fn.calls == [str(worktree)]
    assert find_open_pr_by_branch_fn.calls == [
        ("nosetech/project-a", "feature/136-usage-panel-empty-state")
    ]
    assert append_pr_issue_reference_fn.calls == [
        (
            "nosetech/project-a",
            143,
            136,
            "利用量パネルに空状態UIを追加しました。",
        )
    ]


def test_run_agent_runner_status_in_review_without_matching_branch_pr_logs_warning_only(
    tmp_path: Path,
) -> None:
    """issue #144の再発防止テスト（想定外ケース）。

    `resolve_pr_number`が解決できず、かつworktreeのカレントブランチをheadとする
    OPEN PRも一意に見つからない場合、例外を送出せず警告ログに留め、ラベル遷移等の
    強制操作は行わないことを確認する。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_IN_REVIEW})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "PRを作成しました"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 71): "existing-id"})
    resolve_pr_number_fn = FakeResolvePrNumber(None)
    get_current_branch_fn = FakeGetCurrentBranch("develop")
    find_open_pr_by_branch_fn = FakeFindOpenPrByBranch(None)
    append_pr_issue_reference_fn = FakeAppendPrIssueReference()

    result = run_agent_runner(
        project,
        71,
        "作業を進めてください",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        resolve_pr_number_fn=resolve_pr_number_fn,
        get_current_branch_fn=get_current_branch_fn,
        find_open_pr_by_branch_fn=find_open_pr_by_branch_fn,
        append_pr_issue_reference_fn=append_pr_issue_reference_fn,
    )

    assert result.success is True
    assert labels.labels == {STATUS_IN_REVIEW}
    assert append_pr_issue_reference_fn.calls == []


def test_run_agent_runner_status_in_review_skips_append_when_reference_already_present(
    tmp_path: Path,
) -> None:
    """issue #144の再発防止テスト（重複追記防止）。

    直前の呼び出しで既に`Closes #<issue番号>`をPR本文へ追記済みだが、GitHub側の
    cross-referenceイベント生成がまだ`resolve_pr_number`に反映されていないだけの
    場合、ブランチ一致PRが見つかっても同じ参照を二重に追記しないことを確認する。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_IN_REVIEW})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "PRを作成しました"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 136): "existing-id"})
    resolve_pr_number_fn = FakeResolvePrNumber(None)
    get_current_branch_fn = FakeGetCurrentBranch("feature/136-usage-panel-empty-state")
    find_open_pr_by_branch_fn = FakeFindOpenPrByBranch(
        {
            "number": 143,
            "body": "利用量パネルに空状態UIを追加しました。\n\nCloses #136",
        }
    )
    append_pr_issue_reference_fn = FakeAppendPrIssueReference()

    result = run_agent_runner(
        project,
        136,
        "作業を進めてください",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        resolve_pr_number_fn=resolve_pr_number_fn,
        get_current_branch_fn=get_current_branch_fn,
        find_open_pr_by_branch_fn=find_open_pr_by_branch_fn,
        append_pr_issue_reference_fn=append_pr_issue_reference_fn,
    )

    assert result.success is True
    assert append_pr_issue_reference_fn.calls == []


def test_run_agent_runner_status_in_review_swallows_called_process_error(
    tmp_path: Path,
) -> None:
    """issue #144の再発防止テスト（gh/git呼び出し失敗時の握りつぶし）。

    PR参照補完処理中に`gh`/`git`呼び出しが失敗（`subprocess.CalledProcessError`）
    しても、`run_agent_runner`から例外が伝播しないことを確認する。この処理は
    `DispatchQueue._run_worker`から例外捕捉なしに呼ばれるため、ここで伝播すると
    ワーカースレッドが停止し、対象プロジェクトの以後のディスパッチが永久に
    処理されなくなる（issue #144のコードレビューで指摘）。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_IN_REVIEW})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "PRを作成しました"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 71): "existing-id"})

    def resolve_pr_number_fn(repo: str, issue_number: int) -> int | None:
        raise subprocess.CalledProcessError(1, ["gh", "api", "..."])

    result = run_agent_runner(
        project,
        71,
        "作業を進めてください",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        resolve_pr_number_fn=resolve_pr_number_fn,
    )

    assert result.success is True
    assert labels.labels == {STATUS_IN_REVIEW}


def test_run_agent_runner_writes_log_file_incrementally_with_issue_number_and_output(
    tmp_path: Path,
) -> None:
    """issue #49の再発防止テスト。

    ログファイルは実行開始時点で作成され、NDJSON出力を1行読むたびに追記
    される（プロセス終了後の一括書き出しではない）ことを、フェイクの
    `Popen.stdout`イテレータから供給される各行がログファイルへ反映されて
    いることで確認する。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(
        lines=[result_line({"result": "ok"}), "warn: something\n"], returncode=0
    )
    get_session = FakeGetSessionState({("nosetech/project-a", 7): "existing-id"})

    result = run_agent_runner(
        project,
        7,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
    )

    assert result.log_path == tmp_path / "logs" / "nosetech/project-a" / "20260804T100203.log"
    content = result.log_path.read_text(encoding="utf-8")
    assert "issue: #7" in content
    assert '"result": "ok"' in content
    assert "warn: something" in content


def test_run_agent_runner_passes_stdout_and_merged_stderr_to_popen(tmp_path: Path) -> None:
    """issue #49: `Popen`をPIPE/STDOUTで起動し、標準エラーの取りこぼしを防ぐことを確認する。"""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "ok"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 7): "existing-id"})

    run_agent_runner(
        project,
        7,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
    )

    call_kwargs = popen.calls[0]
    assert call_kwargs["stdout"] == subprocess.PIPE
    assert call_kwargs["stderr"] == subprocess.STDOUT
    assert call_kwargs["text"] is True


def test_run_agent_runner_records_usage_per_model_from_model_usage_payload(
    tmp_path: Path,
) -> None:
    """issue #60: `modelUsage`を破棄せず、モデル別の利用量として記録することを確認する。"""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    payload_line = result_line(
        {
            "result": "実装しました",
            "is_error": False,
            "total_cost_usd": 0.12,
            "modelUsage": {
                "claude-sonnet-5": {
                    "inputTokens": 100,
                    "outputTokens": 50,
                    "cacheCreationInputTokens": 5,
                    "cacheReadInputTokens": 2,
                    "costUSD": 0.12,
                }
            },
        }
    )
    popen = FakePopenFactory(lines=[payload_line], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})
    record_usage_fn = FakeRecordUsage()

    run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        record_usage_fn=record_usage_fn,
        now=FIXED_NOW,
    )

    assert len(record_usage_fn.calls) == 1
    [records] = record_usage_fn.calls
    assert records == [
        UsageRecord(
            repo="nosetech/project-a",
            issue_number=1,
            model="claude-sonnet-5",
            input_tokens=100,
            output_tokens=50,
            cache_creation_input_tokens=5,
            cache_read_input_tokens=2,
            total_cost_usd=0.12,
            is_error=False,
            api_error_status=None,
            error_message=None,
            limit_reset_text=None,
        )
    ]


def test_run_agent_runner_records_limit_reached_with_parsed_reset_text(tmp_path: Path) -> None:
    """issue #60: 429到達時、`result`の自由文から解除予定時刻をパースして記録することを確認する。"""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    payload_line = result_line(
        {
            "is_error": True,
            "api_error_status": 429,
            "result": "You've hit your session limit · resets 1pm (Asia/Tokyo)",
        }
    )
    popen = FakePopenFactory(lines=[payload_line], returncode=1)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})
    record_usage_fn = FakeRecordUsage()

    run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        record_usage_fn=record_usage_fn,
        now=FIXED_NOW,
    )

    assert len(record_usage_fn.calls) == 1
    [records] = record_usage_fn.calls
    assert records == [
        UsageRecord(
            repo="nosetech/project-a",
            issue_number=1,
            model="unknown",
            input_tokens=0,
            output_tokens=0,
            is_error=True,
            api_error_status=429,
            error_message="You've hit your session limit · resets 1pm (Asia/Tokyo)",
            limit_reset_text="resets 1pm (Asia/Tokyo)",
        )
    ]


def _model_stats(output_tokens: int, cost: float) -> dict:
    return {
        "inputTokens": 1,
        "outputTokens": output_tokens,
        "cacheCreationInputTokens": 2,
        "cacheReadInputTokens": 3,
        "costUSD": cost,
    }


def _record_resumed_usage(tmp_path: Path, payloads: list[dict]) -> list[UsageRecord]:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    labels = FakeLabels({STATUS_TODO})
    record_usage_fn = FakeRecordUsage()

    run_agent_runner(
        Project(repo="nosetech/project-a", worktree_path=str(worktree)),
        1,
        "続けて",
        popen=FakePopenFactory(lines=[result_line(p) for p in payloads]),
        post_comment=FakeComments().post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=FakeGetSessionState({("nosetech/project-a", 1): "existing-id"}),
        persist_session_state_fn=FakePersistSessionState(),
        record_usage_fn=record_usage_fn,
        now=FIXED_NOW,
    )

    [records] = record_usage_fn.calls
    return records


def test_run_agent_runner_records_only_this_run_usage_on_resume(tmp_path: Path) -> None:
    """issue #375: 累計の`modelUsage`ではなく、全`result`の増分の合計を記録する。"""
    records = _record_resumed_usage(
        tmp_path,
        [
            {
                "modelUsage": {"claude-sonnet-5": _model_stats(107, 1.07)},
                "model_usage_since_last_result": {"claude-sonnet-5": _model_stats(7, 0.07)},
            },
            {
                "modelUsage": {"claude-sonnet-5": _model_stats(110, 1.10)},
                "model_usage_since_last_result": {
                    "claude-sonnet-5": _model_stats(3, 0.03),
                    "claude-haiku-5": _model_stats(5, 0.01),
                },
            },
        ],
    )

    by_model = {r.model: r for r in records}
    assert by_model.keys() == {"claude-sonnet-5", "claude-haiku-5"}
    sonnet = by_model["claude-sonnet-5"]
    assert (sonnet.input_tokens, sonnet.output_tokens) == (2, 10)
    assert (sonnet.cache_creation_input_tokens, sonnet.cache_read_input_tokens) == (4, 6)
    assert sonnet.total_cost_usd == pytest.approx(0.10)
    assert by_model["claude-haiku-5"].output_tokens == 5


def test_run_agent_runner_warns_when_delta_field_is_missing_on_resume(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """issue #375: フィールドが無ければ`modelUsage`を記録し、警告ログを出す。"""
    records = _record_resumed_usage(
        tmp_path, [{"modelUsage": {"claude-sonnet-5": _model_stats(107, 1.07)}}]
    )

    assert records[0].output_tokens == 107
    assert "model_usage_since_last_result" in caplog.text


def test_run_agent_runner_records_limit_without_cumulative_usage_when_no_calls(
    tmp_path: Path,
) -> None:
    """issue #375: 今回の実行分が空でも累計は使わず、リミット到達の事実は記録する。"""
    records = _record_resumed_usage(
        tmp_path,
        [
            {
                "is_error": True,
                "api_error_status": 429,
                "result": "You've hit your session limit · resets 1pm (Asia/Tokyo)",
                "total_cost_usd": 1.0,
                "usage": {"input_tokens": 9, "output_tokens": 9},
                "modelUsage": {"claude-sonnet-5": _model_stats(100, 1.0)},
                "model_usage_since_last_result": {},
            }
        ],
    )

    [record] = records
    assert (record.model, record.input_tokens, record.output_tokens) == ("unknown", 0, 0)
    assert record.total_cost_usd is None
    assert record.api_error_status == 429


def test_run_agent_runner_does_not_record_usage_when_stdout_is_not_json(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=["not json\n"], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})
    record_usage_fn = FakeRecordUsage()

    run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        record_usage_fn=record_usage_fn,
        now=FIXED_NOW,
    )

    assert record_usage_fn.calls == []


def test_extract_local_llm_usage_report_parses_used_marker() -> None:
    """issue #86: 最終応答中の機械可読マーカー(used: true)をパースできることを確認する。"""
    payload = {
        "result": (
            "## ローカルLLM活用\n"
            "コードレビュー支援でdeepseek-coder-v2:16bを使用しました。\n\n"
            f"{agent_runner.LOCAL_LLM_USAGE_MARKER_PREFIX}\n"
            '{"used": true, "model": "deepseek-coder-v2:16b", '
            '"task_type": "code_review_support", "note": "PRのレビュー補助"}\n'
            "-->"
        )
    }

    report = agent_runner._extract_local_llm_usage_report(
        payload, repo="nosetech/project-a", issue_number=1
    )

    assert report == LocalLlmUsageReport(
        repo="nosetech/project-a",
        issue_number=1,
        used=True,
        model="deepseek-coder-v2:16b",
        task_type="code_review_support",
        note_or_reason="PRのレビュー補助",
    )


def test_extract_local_llm_usage_report_parses_unused_marker_with_reason() -> None:
    payload = {
        "result": (
            "## ローカルLLM活用\n"
            "該当する補助タスクが発生しなかったため使用しませんでした。\n\n"
            f"{agent_runner.LOCAL_LLM_USAGE_MARKER_PREFIX}\n"
            '{"used": false, "reason": "該当する補助タスクが発生しなかった"}\n'
            "-->"
        )
    }

    report = agent_runner._extract_local_llm_usage_report(
        payload, repo="nosetech/project-a", issue_number=1
    )

    assert report == LocalLlmUsageReport(
        repo="nosetech/project-a",
        issue_number=1,
        used=False,
        model=None,
        task_type=None,
        note_or_reason="該当する補助タスクが発生しなかった",
    )


def test_extract_local_llm_usage_report_returns_none_when_marker_missing() -> None:
    payload = {"result": "実装しました。"}

    assert (
        agent_runner._extract_local_llm_usage_report(
            payload, repo="nosetech/project-a", issue_number=1
        )
        is None
    )


def test_extract_local_llm_usage_report_returns_none_when_payload_missing() -> None:
    assert (
        agent_runner._extract_local_llm_usage_report(
            None, repo="nosetech/project-a", issue_number=1
        )
        is None
    )


def test_extract_local_llm_usage_report_returns_none_when_marker_body_is_invalid_json() -> None:
    """issue #78・#82・#84と同種のAI自己申告依存リスク。

    壊れたJSONでも例外にせず記録をスキップすることを確認する。
    """
    payload = {"result": (f"{agent_runner.LOCAL_LLM_USAGE_MARKER_PREFIX}\nnot valid json\n-->")}

    assert (
        agent_runner._extract_local_llm_usage_report(
            payload, repo="nosetech/project-a", issue_number=1
        )
        is None
    )


def test_extract_local_llm_usage_report_ignores_arrow_inside_note_text() -> None:
    """note内に`-->`という部分文字列が含まれても、JSONオブジェクトの範囲だけを

    正しく抽出できることを確認する（`.*?-->`の非貪欲マッチだけだと、note内の
    `-->`で早期に閉じタグとみなしパースが壊れてしまう）。
    """
    payload = {
        "result": (
            f"{agent_runner.LOCAL_LLM_USAGE_MARKER_PREFIX}\n"
            '{"used": true, "model": "deepseek-coder-v2:16b", '
            '"task_type": "code_review_support", '
            '"note": "矢印記法(-->)に言及したレビュー"}\n'
            "-->"
        )
    }

    report = agent_runner._extract_local_llm_usage_report(
        payload, repo="nosetech/project-a", issue_number=1
    )

    assert report == LocalLlmUsageReport(
        repo="nosetech/project-a",
        issue_number=1,
        used=True,
        model="deepseek-coder-v2:16b",
        task_type="code_review_support",
        note_or_reason="矢印記法(-->)に言及したレビュー",
    )


def test_extract_local_llm_usage_report_returns_none_when_used_is_not_a_bool() -> None:
    """issue #78・#82・#84と同種のAI自己申告依存リスク。

    `"used": "false"`のような文字列は`bool()`変換で誤って真になるため、
    真偽値リテラルでない場合は信頼できる自己申告とみなさずスキップすることを
    確認する。
    """
    payload = {
        "result": (
            f"{agent_runner.LOCAL_LLM_USAGE_MARKER_PREFIX}\n"
            '{"used": "false", "reason": "..."}\n'
            "-->"
        )
    }

    assert (
        agent_runner._extract_local_llm_usage_report(
            payload, repo="nosetech/project-a", issue_number=1
        )
        is None
    )


def test_extract_ci_wait_marker_parses_pr_number() -> None:
    """issue #173: 最終応答（またはissueコメント本文）中のCI待機マーカーから

    対象PR番号を抽出できることを確認する。
    """
    text = (
        "CIの完了を待っています。\n\n"
        f'{agent_runner.CI_WAIT_MARKER_PREFIX}\n{{"pr_number": 172}}\n-->'
    )

    assert agent_runner.extract_ci_wait_marker(text) == 172


def test_extract_ci_wait_marker_returns_none_when_marker_missing() -> None:
    assert agent_runner.extract_ci_wait_marker("PRを作成しました。") is None


def test_extract_ci_wait_marker_returns_none_when_text_is_none_or_empty() -> None:
    assert agent_runner.extract_ci_wait_marker(None) is None
    assert agent_runner.extract_ci_wait_marker("") is None


def test_extract_ci_wait_marker_returns_none_when_marker_body_is_invalid_json() -> None:
    text = f"{agent_runner.CI_WAIT_MARKER_PREFIX}\nnot valid json\n-->"

    assert agent_runner.extract_ci_wait_marker(text) is None


def test_extract_ci_wait_marker_returns_none_when_pr_number_is_not_an_int() -> None:
    text = f'{agent_runner.CI_WAIT_MARKER_PREFIX}\n{{"pr_number": "172"}}\n-->'

    assert agent_runner.extract_ci_wait_marker(text) is None


def test_run_agent_runner_records_local_llm_usage_report_from_marker(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    summary = (
        "## ローカルLLM活用\n"
        "コードレビュー支援でdeepseek-coder-v2:16bを使用しました。\n\n"
        f"{agent_runner.LOCAL_LLM_USAGE_MARKER_PREFIX}\n"
        '{"used": true, "model": "deepseek-coder-v2:16b", '
        '"task_type": "code_review_support", "note": "PRのレビュー補助"}\n'
        "-->"
    )
    payload_line = result_line({"result": summary, "is_error": False})
    popen = FakePopenFactory(lines=[payload_line], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})
    record_local_llm_usage_report_fn = FakeRecordLocalLlmUsageReport()

    run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        record_local_llm_usage_report_fn=record_local_llm_usage_report_fn,
        now=FIXED_NOW,
    )

    assert record_local_llm_usage_report_fn.calls == [
        LocalLlmUsageReport(
            repo="nosetech/project-a",
            issue_number=1,
            used=True,
            model="deepseek-coder-v2:16b",
            task_type="code_review_support",
            note_or_reason="PRのレビュー補助",
        )
    ]


def test_run_agent_runner_does_not_record_local_llm_usage_report_when_marker_missing(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    payload_line = result_line({"result": "実装しました。", "is_error": False})
    popen = FakePopenFactory(lines=[payload_line], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})
    record_local_llm_usage_report_fn = FakeRecordLocalLlmUsageReport()

    run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        record_local_llm_usage_report_fn=record_local_llm_usage_report_fn,
        now=FIXED_NOW,
    )

    assert record_local_llm_usage_report_fn.calls == []


def test_cleanup_old_agent_logs_removes_files_older_than_retention_days(tmp_path: Path) -> None:
    repo_log_dir = tmp_path / "nosetech" / "project-a"
    repo_log_dir.mkdir(parents=True)
    old_log = repo_log_dir / "20260101T000000.log"
    old_log.write_text("old", encoding="utf-8")

    now = datetime(2026, 8, 4, 0, 0, 0, tzinfo=UTC)
    old_mtime = (now - timedelta(days=10)).timestamp()
    os.utime(old_log, (old_mtime, old_mtime))

    cleanup_old_agent_logs(repo_log_dir, retention_days=7, now=lambda: now)

    assert not old_log.exists()


def test_cleanup_old_agent_logs_keeps_files_within_retention_days(tmp_path: Path) -> None:
    repo_log_dir = tmp_path / "nosetech" / "project-a"
    repo_log_dir.mkdir(parents=True)
    recent_log = repo_log_dir / "20260803T000000.log"
    recent_log.write_text("recent", encoding="utf-8")

    now = datetime(2026, 8, 4, 0, 0, 0, tzinfo=UTC)
    recent_mtime = (now - timedelta(days=1)).timestamp()
    os.utime(recent_log, (recent_mtime, recent_mtime))

    cleanup_old_agent_logs(repo_log_dir, retention_days=7, now=lambda: now)

    assert recent_log.exists()


def test_cleanup_old_agent_logs_keeps_in_progress_file_regardless_of_filename_timestamp(
    tmp_path: Path,
) -> None:
    """実行開始が保持日数より前でも、mtimeが新しい（実行中の）ファイルは残す。

    `_stream_process_output`は1行書くたびに`flush()`するため、実行中のファイルの
    mtimeは常に「今」に近い。ファイル名の実行開始時刻ではなくmtimeで判定する
    ことで、長時間実行中のファイルが経過日数のカウント対象にならないことを
    確認する（issue #114）。
    """
    repo_log_dir = tmp_path / "nosetech" / "project-a"
    repo_log_dir.mkdir(parents=True)
    in_progress_log = repo_log_dir / "20260101T000000.log"
    in_progress_log.write_text("in progress", encoding="utf-8")

    now = datetime(2026, 8, 4, 0, 0, 0, tzinfo=UTC)
    os.utime(in_progress_log, (now.timestamp(), now.timestamp()))

    cleanup_old_agent_logs(repo_log_dir, retention_days=7, now=lambda: now)

    assert in_progress_log.exists()


def test_cleanup_old_agent_logs_no_op_when_repo_log_dir_missing(tmp_path: Path) -> None:
    cleanup_old_agent_logs(
        tmp_path / "nosetech" / "does-not-exist", retention_days=7, now=lambda: datetime.now(UTC)
    )


def test_run_agent_runner_cleans_up_old_logs_for_same_repo(tmp_path: Path) -> None:
    """run_agent_runner完了時に、同じリポジトリの古いログのみが掃除される。"""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    logs_dir = tmp_path / "logs"
    repo_log_dir = logs_dir / "nosetech/project-a"
    repo_log_dir.mkdir(parents=True)

    old_log = repo_log_dir / "20260101T000000.log"
    old_log.write_text("old", encoding="utf-8")
    old_mtime = (FIXED_NOW() - timedelta(days=10)).timestamp()
    os.utime(old_log, (old_mtime, old_mtime))

    other_repo_log_dir = logs_dir / "nosetech/project-b"
    other_repo_log_dir.mkdir(parents=True)
    other_old_log = other_repo_log_dir / "20260101T000000.log"
    other_old_log.write_text("old", encoding="utf-8")
    os.utime(other_old_log, (old_mtime, old_mtime))

    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "ok"})], returncode=0)
    get_session = FakeGetSessionState({("nosetech/project-a", 1): "existing-id"})

    run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=logs_dir,
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        log_retention_days=7,
    )

    assert not old_log.exists()
    assert other_old_log.exists()


# issue #176: 実行手段（(A) Claude Code CLI直利用／(B) LiteLLM Proxy経由）の
# 切り替え。docs/basic-design.md 3-1「実行手段の切り替え」・4章参照。


def test_build_claude_command_adds_model_flag_when_specified() -> None:
    command = build_claude_command(
        session_id="new-id",
        resume=False,
        repo="nosetech/project-a",
        issue_number=12,
        model="ollama/qwen2.5-coder:7b",
    )

    model_index = command.index("--model")
    assert command[model_index + 1] == "ollama/qwen2.5-coder:7b"


def test_build_claude_command_omits_model_flag_by_default() -> None:
    command = build_claude_command(
        session_id="new-id", resume=False, repo="nosetech/project-a", issue_number=12
    )

    assert "--model" not in command


def test_run_agent_runner_uses_litellm_env_vars_and_model_flag_when_proxy_is_healthy(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(
        repo="nosetech/project-a",
        worktree_path=str(worktree),
        execution_mode=EXECUTION_MODE_LITELLM_PROXY,
        litellm_model="ollama/qwen2.5-coder:7b",
    )
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "実装しました"})], returncode=0)
    get_session = FakeGetSessionState()

    result = run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        new_uuid=FIXED_UUID,
        get_execution_override_fn=lambda repo, issue_number: None,
        persist_execution_override_fn=lambda *args: None,
        check_litellm_health_fn=lambda base_url: True,
        litellm_base_url="http://127.0.0.1:4000",
        litellm_api_key="sk-test",
    )

    assert result.success is True
    call = popen.calls[0]
    assert "--model" in call["cmd"]
    assert call["cmd"][call["cmd"].index("--model") + 1] == "ollama/qwen2.5-coder:7b"
    assert call["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4000"
    assert call["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-test"
    # フォールバック時の警告コメントは投稿されない。
    assert comments.posted == [("nosetech/project-a", 1, "Agent Runner実行結果:\n実装しました")]


def test_run_agent_runner_falls_back_to_claude_code_when_litellm_proxy_unhealthy(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(
        repo="nosetech/project-a",
        worktree_path=str(worktree),
        execution_mode=EXECUTION_MODE_LITELLM_PROXY,
        litellm_model="ollama/qwen2.5-coder:7b",
    )
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "実装しました"})], returncode=0)
    get_session = FakeGetSessionState()

    result = run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        new_uuid=FIXED_UUID,
        get_execution_override_fn=lambda repo, issue_number: None,
        persist_execution_override_fn=lambda *args: None,
        check_litellm_health_fn=lambda base_url: False,
        litellm_base_url="http://127.0.0.1:4000",
        litellm_api_key="sk-test",
    )

    assert result.success is True
    call = popen.calls[0]
    assert "--model" not in call["cmd"]
    assert "ANTHROPIC_BASE_URL" not in call["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in call["env"]
    # フォールバックした旨の警告コメントが最終結果コメントより先に投稿されること。
    assert comments.posted[0][2].startswith(":warning: LiteLLM Proxyに接続できなかった")
    assert comments.posted[1] == ("nosetech/project-a", 1, "Agent Runner実行結果:\n実装しました")


def _run_litellm_proxy_session_guard_case(
    tmp_path: Path,
    *,
    max_session_tokens: int | None,
    max_session_turns: int | None,
    existing_state: SessionState | None,
    context_tokens: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FakeComments, FakePersistSessionState, FakeClearSessionState]:
    """issue #189: 会話量・ターン数上限ガードのテスト共通セットアップ。

    transcriptファイルの探索・パースはtest_session_context_guard.pyで別途検証
    済みのため、ここでは`agent_runner.read_latest_context_tokens`自体を差し
    替えて注入する。
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(
        repo="nosetech/project-a",
        worktree_path=str(worktree),
        execution_mode=EXECUTION_MODE_LITELLM_PROXY,
        litellm_model="ollama/qwen2.5-coder:7b",
    )
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "実装しました"})], returncode=0)
    sessions = {} if existing_state is None else {("nosetech/project-a", 1): existing_state}
    get_session = FakeGetSessionState(sessions)
    persist = FakePersistSessionState()
    clear = FakeClearSessionState()
    monkeypatch.setattr(agent_runner, "read_latest_context_tokens", lambda path: context_tokens)
    guard_settings = SessionGuardSettings(
        max_session_tokens=max_session_tokens, max_session_turns=max_session_turns
    )

    run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=persist,
        clear_session_state_fn=clear,
        resolve_session_guard_settings_fn=lambda litellm_model: guard_settings,
        now=FIXED_NOW,
        new_uuid=FIXED_UUID,
        get_execution_override_fn=lambda repo, issue_number: None,
        persist_execution_override_fn=lambda *args: None,
        check_litellm_health_fn=lambda base_url: True,
        litellm_base_url="http://127.0.0.1:4000",
        litellm_api_key="sk-test",
    )

    return comments, persist, clear


def test_run_agent_runner_resets_session_when_token_threshold_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comments, persist, clear = _run_litellm_proxy_session_guard_case(
        tmp_path,
        max_session_tokens=24000,
        max_session_turns=None,
        existing_state=SessionState("existing-id", 2),
        context_tokens=25000,
        monkeypatch=monkeypatch,
    )

    assert persist.calls == []
    assert clear.calls == [("nosetech/project-a", 1)]
    assert comments.posted[-1][2].startswith(":arrows_counterclockwise:")
    assert "コンテキスト量が上限" in comments.posted[-1][2]


def test_run_agent_runner_resets_session_when_turn_threshold_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comments, persist, clear = _run_litellm_proxy_session_guard_case(
        tmp_path,
        max_session_tokens=None,
        max_session_turns=3,
        existing_state=SessionState("existing-id", 2),
        context_tokens=None,
        monkeypatch=monkeypatch,
    )

    assert persist.calls == []
    assert clear.calls == [("nosetech/project-a", 1)]
    assert comments.posted[-1][2].startswith(":arrows_counterclockwise:")
    assert "ターン数が上限" in comments.posted[-1][2]


def test_run_agent_runner_persists_incremented_turn_when_thresholds_not_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comments, persist, clear = _run_litellm_proxy_session_guard_case(
        tmp_path,
        max_session_tokens=24000,
        max_session_turns=10,
        existing_state=SessionState("existing-id", 2),
        context_tokens=12000,
        monkeypatch=monkeypatch,
    )

    assert clear.calls == []
    assert persist.calls == [("nosetech/project-a", 1, SessionState("existing-id", 3))]
    assert not any(body.startswith(":arrows_counterclockwise:") for (_, _, body) in comments.posted)


def test_run_agent_runner_falls_back_to_turn_count_when_transcript_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """transcriptの読み取りに失敗（None）しても、ターン数上限判定で機能を継続する。"""
    comments, persist, clear = _run_litellm_proxy_session_guard_case(
        tmp_path,
        max_session_tokens=24000,
        max_session_turns=3,
        existing_state=SessionState("existing-id", 2),
        context_tokens=None,
        monkeypatch=monkeypatch,
    )

    assert persist.calls == []
    assert clear.calls == [("nosetech/project-a", 1)]
    assert "ターン数が上限" in comments.posted[-1][2]


def test_run_agent_runner_message_directive_overrides_project_default_and_strips_directive(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "実装しました"})], returncode=0)
    get_session = FakeGetSessionState()
    persisted: list[tuple] = []

    run_agent_runner(
        project,
        1,
        "対応してください\n/model litellm:ollama/qwen2.5-coder:7b",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        new_uuid=FIXED_UUID,
        get_execution_override_fn=lambda repo, issue_number: None,
        persist_execution_override_fn=lambda *args: persisted.append(args),
        check_litellm_health_fn=lambda base_url: True,
        litellm_base_url="http://127.0.0.1:4000",
        litellm_api_key="sk-test",
    )

    call = popen.calls[0]
    prompt = popen.processes[0].stdin.written
    assert "/model" not in prompt
    assert "対応してください" in prompt
    assert call["cmd"][call["cmd"].index("--model") + 1] == "ollama/qwen2.5-coder:7b"
    assert persisted == [
        ("nosetech/project-a", 1, EXECUTION_MODE_LITELLM_PROXY, "ollama/qwen2.5-coder:7b")
    ]


def test_run_agent_runner_strips_stray_anthropic_env_vars_in_claude_code_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LiteLLM Proxy検証作業の残骸等でオーケストレータ自身のプロセス環境に

    ANTHROPIC_BASE_URL/ANTHROPIC_AUTH_TOKENが設定されていても、(A) Claude Code
    CLI直利用時はそれらを子プロセスへ素通しさせないことを確認する（issue #176
    コードレビューでの指摘。素通しさせると、LiteLLM Proxy疎通不能時のフォール
    バック処理が意図せず無効化されうる）。
    """
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://stray-leftover:9999")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-stray-leftover")

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    popen = FakePopenFactory(lines=[result_line({"result": "実装しました"})], returncode=0)
    get_session = FakeGetSessionState()

    run_agent_runner(
        project,
        1,
        "実装して",
        popen=popen,
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=get_session,
        persist_session_state_fn=FakePersistSessionState(),
        now=FIXED_NOW,
        new_uuid=FIXED_UUID,
    )

    call = popen.calls[0]
    assert "ANTHROPIC_BASE_URL" not in call["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in call["env"]


def test_build_failure_comment_includes_error_message(tmp_path: Path) -> None:
    payload = {"type": "result", "is_error": True, "result": "API Error: 400 bad request"}
    log_path = tmp_path / "x.log"

    comment = agent_runner._build_failure_comment(payload, returncode=1, log_path=log_path)

    assert "終了コード: 1" in comment
    assert "エラー内容: API Error: 400 bad request" in comment
    assert f"ログ: {log_path}" in comment


def test_build_failure_comment_truncates_long_error_message(tmp_path: Path) -> None:
    long_text = "a" * (agent_runner._FAILURE_COMMENT_ERROR_MAX_CHARS + 500)
    payload = {"type": "result", "is_error": True, "result": long_text}

    comment = agent_runner._build_failure_comment(
        payload, returncode=1, log_path=tmp_path / "x.log"
    )

    assert "a" * agent_runner._FAILURE_COMMENT_ERROR_MAX_CHARS in comment
    assert "a" * (agent_runner._FAILURE_COMMENT_ERROR_MAX_CHARS + 1) not in comment
    assert "省略" in comment


@pytest.mark.parametrize("payload", [None, {"type": "result", "is_error": True, "result": ""}])
def test_build_failure_comment_falls_back_to_log_path_only(
    payload: dict | None, tmp_path: Path
) -> None:
    log_path = tmp_path / "x.log"

    comment = agent_runner._build_failure_comment(payload, returncode=2, log_path=log_path)

    assert comment == f":warning: Agent Runnerが異常終了しました（終了コード: 2）。ログ: {log_path}"


# issue #149: config/prompts.yamlの上書きが次回起動のsystem promptに反映されること。


def _system_prompt_of(command: list[str]) -> str:
    return command[command.index("--append-system-prompt") + 1]


def test_build_claude_command_uses_prompt_override(_isolated_prompts_path) -> None:
    from orchestrator.agent_runner import AGENT_RUNNER_PROMPT_SPECS
    from orchestrator.prompts import save_prompt_override

    spec = next(s for s in AGENT_RUNNER_PROMPT_SPECS if s.key == "pr_instruction")
    save_prompt_override(spec, "独自ルール: {repo} #{issue_number}")

    command = build_claude_command(session_id="s", resume=False, repo="o/r", issue_number=5)

    prompt = _system_prompt_of(command)
    assert "独自ルール: o/r #5" in prompt
    assert spec.default not in prompt


def test_build_claude_command_includes_dev_instance_instruction(_isolated_prompts_path) -> None:
    from orchestrator.agent_runner import (
        AGENT_RUNNER_DEV_INSTANCE_INSTRUCTION,
        AGENT_RUNNER_PROMPT_SPECS,
    )
    from orchestrator.prompts import save_prompt_override

    command = build_claude_command(session_id="s", resume=False, repo="o/r", issue_number=5)
    prompt = _system_prompt_of(command)
    assert AGENT_RUNNER_DEV_INSTANCE_INSTRUCTION in prompt
    assert "./bin/dev_instance.sh stop" in prompt
    assert "pkill" in prompt

    spec = next(s for s in AGENT_RUNNER_PROMPT_SPECS if s.key == "dev_instance_instruction")
    save_prompt_override(spec, "独自の起動停止ルール")
    overridden = _system_prompt_of(
        build_claude_command(session_id="s", resume=False, repo="o/r", issue_number=5)
    )
    assert "独自の起動停止ルール" in overridden
    assert AGENT_RUNNER_DEV_INSTANCE_INSTRUCTION not in overridden


def test_build_claude_command_includes_language_instruction(_isolated_prompts_path) -> None:
    from orchestrator.agent_runner import (
        AGENT_RUNNER_LANGUAGE_INSTRUCTION,
        AGENT_RUNNER_PROMPT_SPECS,
    )
    from orchestrator.prompts import save_prompt_override

    command = build_claude_command(session_id="s", resume=False, repo="o/r", issue_number=5)
    prompt = _system_prompt_of(command)
    assert "すべて日本語で書いてください" in prompt
    assert "{user_name}" not in prompt

    spec = next(s for s in AGENT_RUNNER_PROMPT_SPECS if s.key == "language_instruction")
    save_prompt_override(spec, "独自の言語ルール")
    overridden = _system_prompt_of(
        build_claude_command(session_id="s", resume=False, repo="o/r", issue_number=5)
    )
    assert "独自の言語ルール" in overridden
    assert AGENT_RUNNER_LANGUAGE_INSTRUCTION not in overridden


def test_build_claude_command_without_overrides_renders_placeholders() -> None:
    command = build_claude_command(session_id="s", resume=False, repo="o/r", issue_number=5)

    prompt = _system_prompt_of(command)
    assert "o/r#5" in prompt
    assert "{repo}" not in prompt
    assert "{issue_number}" not in prompt
    # JSON例示の波括弧は置換の影響を受けず、そのまま残る。
    assert '{"pr_number": <PR番号（整数）>}' in prompt


def test_build_claude_command_replaces_user_name_in_instructions(_isolated_prompts_path) -> None:
    from orchestrator.prompts import USER_NAME_SPEC, save_prompt_override

    default_prompt = _system_prompt_of(
        build_claude_command(session_id="s", resume=False, repo="o/r", issue_number=5)
    )
    assert "ユーザーの判断が必要だと自ら判断した場合" in default_prompt
    assert "{user_name}" not in default_prompt

    save_prompt_override(USER_NAME_SPEC, "山田さん")
    prompt = _system_prompt_of(
        build_claude_command(session_id="s", resume=False, repo="o/r", issue_number=5)
    )

    assert "山田さんの判断が必要だと自ら判断した場合" in prompt
    assert "山田さん向けの状況報告" in prompt
    assert "ユーザー" not in prompt
    assert "{user_name}" not in prompt


def _run_limit_failure(tmp_path: Path, project: Project, message: str = "実装して") -> str:
    labels = FakeLabels({STATUS_TODO})
    comments = FakeComments()
    payload_line = result_line(
        {
            "is_error": True,
            "api_error_status": 429,
            "result": "You've hit your session limit · resets 1pm (Asia/Tokyo)",
        }
    )
    run_agent_runner(
        project,
        1,
        message,
        popen=FakePopenFactory(lines=[payload_line], returncode=1),
        post_comment=comments.post_comment,
        get_labels=labels.get_labels,
        add_label=labels.add_label,
        remove_label=labels.remove_label,
        logs_dir=tmp_path / "logs",
        get_session_state_fn=FakeGetSessionState({("nosetech/project-a", 1): "existing-id"}),
        persist_session_state_fn=FakePersistSessionState(),
        record_usage_fn=FakeRecordUsage(),
        now=FIXED_NOW,
    )
    assert labels.labels == {STATUS_NEEDS_HUMAN_DECISION}
    return comments.posted[0][2]


def test_run_agent_runner_limit_failure_adds_limit_wait_marker(tmp_path: Path) -> None:
    """issue #331: 解除予定時刻を変換できれば自動再開マーカーを付けて判断待ちにする。"""
    from orchestrator.limit_wait import build_limit_resume_message, extract_limit_wait_marker

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(repo="nosetech/project-a", worktree_path=str(worktree))

    wait = extract_limit_wait_marker(_run_limit_failure(tmp_path, project))
    assert wait is not None
    assert wait.reset_at == datetime(2026, 8, 4, 4, 0, tzinfo=UTC)  # JST 13:00
    assert wait.attempt == 1

    # 自動再開後にまた429になった場合は連続回数を引き継ぐ
    resumed = _run_limit_failure(tmp_path, project, build_limit_resume_message(1))
    wait = extract_limit_wait_marker(resumed)
    assert wait is not None and wait.attempt == 2


def test_run_agent_runner_limit_failure_without_marker_when_auto_resume_disabled(
    tmp_path: Path,
) -> None:
    from orchestrator.limit_wait import extract_limit_wait_marker

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    project = Project(
        repo="nosetech/project-a", worktree_path=str(worktree), limit_auto_resume=False
    )
    assert extract_limit_wait_marker(_run_limit_failure(tmp_path, project)) is None
