"""orchestrator.config の単体テスト。

環境変数 PROJECTS_CONFIG_PATH でのconfigファイルパス上書き（README「リリース・
日常運用」、運用・開発インスタンスの同時起動対応）を検証する。
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from orchestrator.config import (
    CONFIG_PATH_ENV,
    DEFAULT_CI_WAIT_TIMEOUT_HOURS,
    DEFAULT_DASHBOARD_SETTINGS,
    DEFAULT_LITELLM_HEALTH_TIMEOUT_SECONDS,
    DEFAULT_LOG_RETENTION_DAYS,
    DEFAULT_OLLAMA_BENCH_TIMEOUT_SECONDS,
    DEFAULT_POLLING_INTERVAL_SECONDS,
    EXECUTION_MODE_CLAUDE_CODE,
    EXECUTION_MODE_LITELLM_PROXY,
    Project,
    _detect_repo_root,
    load_ci_wait_timeout_hours,
    load_dashboard_settings,
    load_github_token,
    load_litellm_health_timeout_seconds,
    load_log_retention_days,
    load_ollama_bench_timeout_seconds,
    load_poll_closed_issue_limit,
    load_polling_failure_alert_threshold,
    load_polling_interval_seconds,
    load_projects,
    update_project_execution_settings,
)


def test_load_projects_reads_config_path_env_var_when_arg_omitted(
    monkeypatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "dev-projects.yaml"
    config_path.write_text(
        "projects:\n  - repo: nosetech/project-a\n    worktree_path: /tmp/project-a\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(CONFIG_PATH_ENV, str(config_path))

    projects = load_projects()

    assert [p.repo for p in projects] == ["nosetech/project-a"]


def test_load_projects_explicit_arg_takes_precedence_over_env_var(
    monkeypatch, tmp_path: Path
) -> None:
    env_config_path = tmp_path / "env-projects.yaml"
    env_config_path.write_text(
        "projects:\n  - repo: nosetech/env-project\n    worktree_path: /tmp/env-project\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(CONFIG_PATH_ENV, str(env_config_path))

    explicit_config_path = tmp_path / "explicit-projects.yaml"
    explicit_config_path.write_text(
        "projects:\n"
        "  - repo: nosetech/explicit-project\n"
        "    worktree_path: /tmp/explicit-project\n",
        encoding="utf-8",
    )

    projects = load_projects(config_path=explicit_config_path)

    assert [p.repo for p in projects] == ["nosetech/explicit-project"]


def test_load_log_retention_days_returns_default_when_key_absent(tmp_path: Path) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text(
        "projects:\n  - repo: nosetech/project-a\n    worktree_path: /tmp/project-a\n",
        encoding="utf-8",
    )

    assert load_log_retention_days(config_path=config_path) == DEFAULT_LOG_RETENTION_DAYS


def test_load_log_retention_days_reads_custom_value(tmp_path: Path) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text(
        "projects: []\nlog_retention_days: 14\n",
        encoding="utf-8",
    )

    assert load_log_retention_days(config_path=config_path) == 14


def test_load_log_retention_days_clamps_non_positive_value_to_one(tmp_path: Path) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text(
        "projects: []\nlog_retention_days: 0\n",
        encoding="utf-8",
    )

    assert load_log_retention_days(config_path=config_path) == 1


def test_detect_repo_root_uses_file_ancestor_for_editable_install(tmp_path: Path) -> None:
    repo_root = tmp_path / "producer-desk"
    (repo_root / "orchestrator" / "orchestrator").mkdir(parents=True)
    (repo_root / "orchestrator" / "pyproject.toml").write_text("", encoding="utf-8")
    module_file = repo_root / "orchestrator" / "orchestrator" / "config.py"

    assert _detect_repo_root(str(module_file)) == repo_root


def test_detect_repo_root_falls_back_to_cwd_for_wheel_install(monkeypatch, tmp_path: Path) -> None:
    site_packages = tmp_path / "venv" / "lib" / "python3.11" / "site-packages"
    (site_packages / "orchestrator").mkdir(parents=True)
    module_file = site_packages / "orchestrator" / "config.py"
    cwd = tmp_path / "producer-desk-0.1.0"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    assert _detect_repo_root(str(module_file)) == cwd


# issue #176: 実行手段（(A) Claude Code CLI直利用／(B) LiteLLM Proxy経由）の
# プロジェクトごとのデフォルト設定。docs/basic-design.md 4章参照。


def test_project_defaults_to_claude_code_execution_mode() -> None:
    project = Project(repo="nosetech/project-a", worktree_path="/tmp/project-a")

    assert project.execution_mode == EXECUTION_MODE_CLAUDE_CODE
    assert project.litellm_model is None


def test_project_rejects_unknown_execution_mode() -> None:
    with pytest.raises(ValueError, match="execution_mode"):
        Project(repo="nosetech/project-a", worktree_path="/tmp/project-a", execution_mode="bogus")


def test_project_rejects_litellm_proxy_without_model() -> None:
    with pytest.raises(ValueError, match="litellm_model"):
        Project(
            repo="nosetech/project-a",
            worktree_path="/tmp/project-a",
            execution_mode=EXECUTION_MODE_LITELLM_PROXY,
        )


def test_load_projects_reads_execution_mode_fields(tmp_path: Path) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text(
        "projects:\n"
        "  - repo: nosetech/project-a\n"
        "    worktree_path: /tmp/project-a\n"
        "    execution_mode: litellm_proxy\n"
        "    litellm_model: ollama/qwen2.5-coder:7b\n",
        encoding="utf-8",
    )

    projects = load_projects(config_path=config_path)

    assert projects[0].execution_mode == EXECUTION_MODE_LITELLM_PROXY
    assert projects[0].litellm_model == "ollama/qwen2.5-coder:7b"


def test_update_project_execution_settings_persists_and_returns_updated_project(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text(
        "projects:\n"
        "  - repo: nosetech/project-a\n"
        "    worktree_path: /tmp/project-a\n"
        "  - repo: nosetech/project-b\n"
        "    worktree_path: /tmp/project-b\n",
        encoding="utf-8",
    )

    updated = update_project_execution_settings(
        "nosetech/project-a",
        EXECUTION_MODE_LITELLM_PROXY,
        "ollama/qwen2.5-coder:7b",
        config_path=config_path,
    )

    assert updated.execution_mode == EXECUTION_MODE_LITELLM_PROXY
    assert updated.litellm_model == "ollama/qwen2.5-coder:7b"

    reloaded = load_projects(config_path=config_path)
    project_a = next(p for p in reloaded if p.repo == "nosetech/project-a")
    project_b = next(p for p in reloaded if p.repo == "nosetech/project-b")
    assert project_a.execution_mode == EXECUTION_MODE_LITELLM_PROXY
    assert project_a.litellm_model == "ollama/qwen2.5-coder:7b"
    # 他プロジェクトのエントリは変更されないこと。
    assert project_b.execution_mode == EXECUTION_MODE_CLAUDE_CODE


def test_update_project_execution_settings_clears_litellm_model_when_reverting(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text(
        "projects:\n"
        "  - repo: nosetech/project-a\n"
        "    worktree_path: /tmp/project-a\n"
        "    execution_mode: litellm_proxy\n"
        "    litellm_model: ollama/qwen2.5-coder:7b\n",
        encoding="utf-8",
    )

    update_project_execution_settings(
        "nosetech/project-a", EXECUTION_MODE_CLAUDE_CODE, None, config_path=config_path
    )

    reloaded = load_projects(config_path=config_path)
    assert reloaded[0].execution_mode == EXECUTION_MODE_CLAUDE_CODE
    assert reloaded[0].litellm_model is None


def test_update_project_execution_settings_rejects_unknown_repo(tmp_path: Path) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text(
        "projects:\n  - repo: nosetech/project-a\n    worktree_path: /tmp/project-a\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="未登録"):
        update_project_execution_settings(
            "nosetech/unknown", EXECUTION_MODE_CLAUDE_CODE, None, config_path=config_path
        )


def test_update_project_execution_settings_rejects_litellm_proxy_without_model(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text(
        "projects:\n  - repo: nosetech/project-a\n    worktree_path: /tmp/project-a\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="litellm_model"):
        update_project_execution_settings(
            "nosetech/project-a", EXECUTION_MODE_LITELLM_PROXY, None, config_path=config_path
        )


def test_update_project_execution_settings_ignores_stray_litellm_model_for_claude_code(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text(
        "projects:\n  - repo: nosetech/project-a\n    worktree_path: /tmp/project-a\n",
        encoding="utf-8",
    )

    updated = update_project_execution_settings(
        "nosetech/project-a", EXECUTION_MODE_CLAUDE_CODE, "stray-model", config_path=config_path
    )

    assert updated.litellm_model is None
    reloaded = load_projects(config_path=config_path)
    assert reloaded[0].litellm_model is None


def test_update_project_execution_settings_is_thread_safe_under_concurrent_writes(
    tmp_path: Path,
) -> None:
    """issue #176コードレビューでの指摘: read-modify-writeのlost updateを防ぐ。

    別プロジェクト宛の更新が同時に来ても、両方の変更が失われず反映されること
    を確認する（`_PROJECTS_YAML_WRITE_LOCK`で直列化しているため）。
    """
    config_path = tmp_path / "projects.yaml"
    config_path.write_text(
        "projects:\n"
        "  - repo: nosetech/project-a\n"
        "    worktree_path: /tmp/project-a\n"
        "  - repo: nosetech/project-b\n"
        "    worktree_path: /tmp/project-b\n",
        encoding="utf-8",
    )

    errors: list[Exception] = []

    def _update(repo: str, model: str) -> None:
        try:
            update_project_execution_settings(
                repo, EXECUTION_MODE_LITELLM_PROXY, model, config_path=config_path
            )
        except Exception as e:  # pragma: no cover - 失敗時のみ使う
            errors.append(e)

    threads = [
        threading.Thread(target=_update, args=("nosetech/project-a", "model-a")) for _ in range(10)
    ] + [
        threading.Thread(target=_update, args=("nosetech/project-b", "model-b")) for _ in range(10)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    reloaded = load_projects(config_path=config_path)
    project_a = next(p for p in reloaded if p.repo == "nosetech/project-a")
    project_b = next(p for p in reloaded if p.repo == "nosetech/project-b")
    assert project_a.litellm_model == "model-a"
    assert project_b.litellm_model == "model-b"


def test_project_replace_execution_settings_updates_atomically() -> None:
    project = Project(repo="nosetech/project-a", worktree_path="/tmp/project-a")

    project.replace_execution_settings(EXECUTION_MODE_LITELLM_PROXY, "model-a")

    assert project.snapshot_execution_settings() == (EXECUTION_MODE_LITELLM_PROXY, "model-a")


def test_project_replace_execution_settings_validates_before_mutating() -> None:
    project = Project(repo="nosetech/project-a", worktree_path="/tmp/project-a")

    with pytest.raises(ValueError, match="litellm_model"):
        project.replace_execution_settings(EXECUTION_MODE_LITELLM_PROXY, None)

    # バリデーション失敗時は既存の設定が変更されないこと。
    assert project.snapshot_execution_settings() == (EXECUTION_MODE_CLAUDE_CODE, None)


def test_project_snapshot_execution_settings_never_observes_torn_write() -> None:
    """`replace_execution_settings`実行中の別スレッドから見て、

    execution_mode/litellm_modelの片方だけが更新された不整合な組み合わせが
    観測されないことを確認する（issue #176コードレビューでの指摘）。
    """
    project = Project(repo="nosetech/project-a", worktree_path="/tmp/project-a")
    observed: list[tuple[str, str | None]] = []
    stop = threading.Event()

    def _reader() -> None:
        while not stop.is_set():
            observed.append(project.snapshot_execution_settings())

    reader = threading.Thread(target=_reader)
    reader.start()
    for i in range(200):
        project.replace_execution_settings(EXECUTION_MODE_LITELLM_PROXY, f"model-{i}")
        project.replace_execution_settings(EXECUTION_MODE_CLAUDE_CODE, None)
    stop.set()
    reader.join()

    valid = {(EXECUTION_MODE_CLAUDE_CODE, None)} | {
        (EXECUTION_MODE_LITELLM_PROXY, f"model-{i}") for i in range(200)
    }
    assert all(snapshot in valid for snapshot in observed)


def _write_config(tmp_path: Path, extra: str) -> Path:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text(f"projects: []\n{extra}", encoding="utf-8")
    return config_path


def test_timing_settings_default_to_previous_hardcoded_values(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, "")

    assert load_polling_interval_seconds(config_path) == DEFAULT_POLLING_INTERVAL_SECONDS == 300
    assert load_ci_wait_timeout_hours(config_path) == DEFAULT_CI_WAIT_TIMEOUT_HOURS == 6
    assert load_litellm_health_timeout_seconds(config_path) == (
        DEFAULT_LITELLM_HEALTH_TIMEOUT_SECONDS
    )
    assert load_ollama_bench_timeout_seconds(config_path) == DEFAULT_OLLAMA_BENCH_TIMEOUT_SECONDS
    assert load_dashboard_settings(config_path) == DEFAULT_DASHBOARD_SETTINGS


def test_timing_settings_can_be_overridden(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path,
        "polling_interval_seconds: 60\n"
        "ci_wait_timeout_hours: 1.5\n"
        "litellm_health_timeout_seconds: 1\n"
        "ollama_bench_timeout_seconds: 600\n"
        "issue_cache_ttl_seconds: 120\n"
        "dashboard_poll_interval_seconds: 10\n"
        "sync_tick_interval_seconds: 5\n",
    )

    assert load_polling_interval_seconds(config_path) == 60
    assert load_ci_wait_timeout_hours(config_path) == 1.5
    assert load_litellm_health_timeout_seconds(config_path) == 1
    assert load_ollama_bench_timeout_seconds(config_path) == 600
    assert load_dashboard_settings(config_path) == {
        "issue_cache_ttl_seconds": 120,
        "dashboard_poll_interval_seconds": 10,
        "sync_tick_interval_seconds": 5,
    }


@pytest.mark.parametrize("value", ["0", "-5", "abc", "true"])
def test_timing_settings_reject_invalid_values(tmp_path: Path, value: str) -> None:
    config_path = _write_config(tmp_path, f"polling_interval_seconds: {value}\n")

    with pytest.raises(ValueError, match="polling_interval_seconds"):
        load_polling_interval_seconds(config_path)


def test_ollama_bench_timeout_falls_back_to_default_without_config_file(tmp_path: Path) -> None:
    assert (
        load_ollama_bench_timeout_seconds(tmp_path / "missing.yaml")
        == DEFAULT_OLLAMA_BENCH_TIMEOUT_SECONDS
    )


def test_load_github_token_reads_value_and_strips(tmp_path: Path) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text("projects: []\ngithub_token: ' ghp_abc '\n", encoding="utf-8")

    assert load_github_token(config_path=config_path) == "ghp_abc"


def test_load_github_token_returns_none_when_absent_or_empty(tmp_path: Path) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text("projects: []\n", encoding="utf-8")
    assert load_github_token(config_path=config_path) is None

    config_path.write_text("projects: []\ngithub_token: ''\n", encoding="utf-8")
    assert load_github_token(config_path=config_path) is None


def test_load_github_token_rejects_non_string(tmp_path: Path) -> None:
    config_path = tmp_path / "projects.yaml"
    config_path.write_text("projects: []\ngithub_token: 123\n", encoding="utf-8")

    with pytest.raises(ValueError):
        load_github_token(config_path=config_path)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, False), ("", False), ("0", False), ("1", True), ("true", True), (" TRUE ", True)],
)
def test_is_read_only(monkeypatch, value, expected) -> None:
    from orchestrator.config import READ_ONLY_ENV, is_read_only

    if value is None:
        monkeypatch.delenv(READ_ONLY_ENV, raising=False)
    else:
        monkeypatch.setenv(READ_ONLY_ENV, value)
    assert is_read_only() is expected


def test_polling_fetch_settings_default(tmp_path: Path) -> None:
    # issue #360: Closedの取得件数は既定50、連続失敗の通知閾値は既定3。
    config_path = _write_config(tmp_path, "")

    assert load_poll_closed_issue_limit(config_path) == 50
    assert load_polling_failure_alert_threshold(config_path) == 3


def test_polling_fetch_settings_can_be_overridden(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path, "poll_closed_issue_limit: 20\npolling_failure_alert_threshold: 5\n"
    )

    assert load_poll_closed_issue_limit(config_path) == 20
    assert load_polling_failure_alert_threshold(config_path) == 5


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "true", "'50'"])
def test_polling_fetch_settings_reject_invalid_values(tmp_path: Path, value: str) -> None:
    config_path = _write_config(tmp_path, f"poll_closed_issue_limit: {value}\n")

    with pytest.raises(ValueError, match="poll_closed_issue_limit"):
        load_poll_closed_issue_limit(config_path)
