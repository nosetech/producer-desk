"""外部コマンド（主に`gh`/`git`）の失敗をログ用の文字列に整形する（issue #354）。

`subprocess.CalledProcessError`の`str()`は「Command ... returned non-zero exit status 1.」
のみで`stderr`を含まないため、ログからは失敗原因（GitHub APIの5xx・レート制限・
ネットワーク断・認証エラー等）を特定できない。ここで`returncode`・`stderr`・`stdout`を
含めた説明文字列を作る。出力は切り詰め、トークン類はマスクする。
"""

from __future__ import annotations

import re
import subprocess

# 1ストリーム（stderr/stdout）あたりの最大文字数。ログ・Slack通知が膨らみすぎないため。
DEFAULT_MAX_OUTPUT_CHARS = 2000

_MASK = "***"

# `gh`/`git`の出力に紛れ込みうる認証情報。GitHubのトークン形式（`ghp_`等・
# fine-grained PAT）、`Authorization: Bearer/token ...`ヘッダ、URLに埋め込まれた
# 認証情報（`https://user:token@github.com`）、`token=...`形式の値を対象にする。
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})"), _MASK),
    (
        re.compile(r"(?i)\b(bearer|authorization:\s*token)(\s+)[A-Za-z0-9._\-]{16,}"),
        rf"\1\2{_MASK}",
    ),
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), rf"\1{_MASK}@"),
    (
        re.compile(r"(?i)\b(\w*token|password|secret)=[^\s&]+"),
        rf"\1={_MASK}",
    ),
)


def mask_secrets(text: str) -> str:
    """トークン等の機微情報をマスクする。"""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _to_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}...（{len(text) - max_chars}文字省略）"


def _format_cmd(cmd: object) -> str:
    if isinstance(cmd, (list, tuple)):
        return " ".join(_to_text(c) if isinstance(c, bytes) else str(c) for c in cmd)
    return _to_text(cmd) if isinstance(cmd, bytes) else str(cmd)


def format_process_error(
    error: subprocess.CalledProcessError | subprocess.TimeoutExpired,
    *,
    max_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> str:
    """`CalledProcessError`/`TimeoutExpired`を、コマンド・終了コード・stderr・stdoutを含む1つの文字列にする。

    `stderr`/`stdout`は`str`/`bytes`/`None`のいずれもありうる。空のストリームは省略する。
    コマンド・各ストリームは機微情報をマスクしたうえで`max_chars`文字で切り詰める。
    """

    # 切り詰めでトークンが途中で切れるとマスクのパターンに一致しなくなるため、
    # マスクしてから切り詰める。
    def clip(text: str) -> str:
        return _truncate(mask_secrets(text), max_chars)

    # コマンドにも`gh api graphql`のクエリやコメント本文が入りうるため切り詰める。
    parts = [f"command: {clip(_format_cmd(error.cmd))}"]
    if isinstance(error, subprocess.TimeoutExpired):
        parts.append(f"timeout: {error.timeout}秒")
    else:
        parts.append(f"returncode: {error.returncode}")
    stderr = _to_text(error.stderr).strip()
    stdout = _to_text(error.stdout).strip()
    parts.append(f"stderr: {clip(stderr) if stderr else '(なし)'}")
    if stdout:
        parts.append(f"stdout: {clip(stdout)}")
    return ", ".join(parts)


def describe_error(error: BaseException, *, max_chars: int = DEFAULT_MAX_OUTPUT_CHARS) -> str:
    """任意の例外を`型名: 説明`にする。外部コマンドの失敗なら`stderr`等も含める。"""
    if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        return f"{type(error).__name__}: {format_process_error(error, max_chars=max_chars)}"
    return _truncate(mask_secrets(f"{type(error).__name__}: {error}"), max_chars)
