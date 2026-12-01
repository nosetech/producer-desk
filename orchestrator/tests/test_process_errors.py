"""orchestrator.process_errors の単体テスト（issue #354）。"""

from __future__ import annotations

import subprocess

from orchestrator.process_errors import describe_error, format_process_error, mask_secrets


def _error(stderr: object, stdout: object = None) -> subprocess.CalledProcessError:
    return subprocess.CalledProcessError(
        1, ["gh", "pr", "list", "--repo", "o/r"], output=stdout, stderr=stderr
    )


def test_format_includes_command_returncode_and_str_stderr() -> None:
    text = format_process_error(_error("HTTP 502: Bad Gateway\n"))
    assert "command: gh pr list --repo o/r" in text
    assert "returncode: 1" in text
    assert "stderr: HTTP 502: Bad Gateway" in text
    assert "stdout" not in text


def test_format_decodes_bytes_stderr_and_stdout() -> None:
    text = format_process_error(_error(b"API rate limit exceeded", b"partial"))
    assert "stderr: API rate limit exceeded" in text
    assert "stdout: partial" in text


def test_format_handles_none_stderr() -> None:
    text = format_process_error(_error(None))
    assert "stderr: (なし)" in text


def test_format_truncates_long_output() -> None:
    text = format_process_error(_error("x" * 50), max_chars=10)
    assert "stderr: xxxxxxxxxx...（40文字省略）" in text


def test_format_timeout_expired() -> None:
    err = subprocess.TimeoutExpired(["gh", "issue", "list"], 30, stderr=b"slow")
    text = format_process_error(err)
    assert "timeout: 30秒" in text
    assert "stderr: slow" in text


def test_format_masks_secrets() -> None:
    token = "ghp_" + "a" * 36
    text = format_process_error(
        _error(f"bad credentials {token}; Authorization: Bearer abcdefghijklmnopqrstu")
    )
    assert token not in text
    assert "abcdefghijklmnopqrstu" not in text
    assert "***" in text


def test_mask_secrets_patterns() -> None:
    assert mask_secrets("github_pat_" + "B" * 30) == "***"
    assert mask_secrets("https://user:s3cret@github.com/o/r") == "https://***@github.com/o/r"
    assert mask_secrets("url?access_token=abc123&x=1") == "url?access_token=***&x=1"
    assert mask_secrets("HTTP 502: Bad Gateway") == "HTTP 502: Bad Gateway"


def test_describe_error_for_process_and_generic_errors() -> None:
    assert describe_error(_error("boom")).startswith("CalledProcessError: command: gh pr list")
    assert "stderr: boom" in describe_error(_error("boom"))
    assert describe_error(RuntimeError("x")) == "RuntimeError: x"
