"""dist/scripts/migrate.sh の統合テスト。

配布パッケージのバージョンアップ時に、旧展開先ディレクトリのユーザー固有
状態ファイル（config/projects.yaml・config/usage.db・config/sessions.json・
config/snippets.yaml・config/prompts.yaml・config/execution_overrides.json・
config/litellm_config.yaml・.env・logs/）を新展開先ディレクトリへ引き継ぐ
マイグレーションツール（issue #155、issue #358で定型文等を追加）。
純粋なbashスクリプトのため専用のテストフレームワークは持ち込まず、
subprocessで実際に実行してファイルシステム上の結果を検証する。
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

MIGRATE_SCRIPT = Path(__file__).resolve().parents[2] / "dist" / "scripts" / "migrate.sh"


# issue #358: ダッシュボード等で作成・編集されるconfig/配下の状態ファイル。
EXTRA_STATE_FILES = {
    "snippets.yaml": (
        "snippets:\n  - id: 0123456789ab\n    title: 確認\n    body: 確認してください\n"
    ),
    "prompts.yaml": "prompts:\n  status_instruction: カスタム指示\n",
    "litellm_config.yaml": "model_list:\n  - model_name: local\n",
    "execution_overrides.json": '{"nosetech/project-a#1": "claude_code"}',
}


def _make_old_root(tmp_path: Path) -> Path:
    old_root = tmp_path / "old-producer-desk"
    (old_root / "config").mkdir(parents=True)
    (old_root / "config" / "projects.yaml").write_text(
        "projects:\n  - repo: nosetech/project-a\n    worktree_path: /tmp/project-a\n",
        encoding="utf-8",
    )
    (old_root / "config" / "sessions.json").write_text(
        '{"nosetech/project-a#1": "session-abc"}', encoding="utf-8"
    )
    (old_root / ".env").write_text(
        "SLACK_WEBHOOK_URL=https://hooks.slack.com/x\n", encoding="utf-8"
    )
    for name, content in EXTRA_STATE_FILES.items():
        (old_root / "config" / name).write_text(content, encoding="utf-8")

    db_path = old_root / "config" / "usage.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE usage_records (id INTEGER PRIMARY KEY, repo TEXT)")
        conn.execute("INSERT INTO usage_records (repo) VALUES ('nosetech/project-a')")
        # dist/scripts/migrate.shのEXPECTED_USAGE_DB_SCHEMA_VERSION
        # （orchestrator/orchestrator/usage_store.pyのSCHEMA_VERSIONと同じ値）と
        # 一致させる。
        conn.execute("PRAGMA user_version = 2")

    logs_dir = old_root / "logs" / "nosetech-project-a"
    logs_dir.mkdir(parents=True)
    (logs_dir / "run.log").write_text("dummy\n", encoding="utf-8")

    return old_root


def _make_new_root(tmp_path: Path) -> Path:
    new_root = tmp_path / "new-producer-desk"
    (new_root / "scripts").mkdir(parents=True)
    (new_root / "config").mkdir(parents=True)
    shutil.copy2(MIGRATE_SCRIPT, new_root / "scripts" / "migrate.sh")
    (new_root / "scripts" / "migrate.sh").chmod(0o755)
    return new_root


FAKE_GH = """#!/bin/bash
# テスト用の偽gh。呼び出しを$FAKE_GH_LOGへ追記する（実リポジトリには触れない）。
echo "$*" >> "$FAKE_GH_LOG"
case "$1 $2" in
    "auth status") [ "${FAKE_GH_UNAUTH:-0}" = 1 ] && exit 1; exit 0 ;;
    "label list")
        case "$*" in *"${FAKE_GH_FAIL_REPO:-@@none@@}"*) exit 1 ;; esac
        printf '%s\\n' ${FAKE_GH_EXISTING:-}
        exit 0 ;;
    "label create") exit 0 ;;
esac
exit 0
"""


def _install_fake_gh(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    return bin_dir


def _run_migrate(new_root: Path, *args: str, env: dict | None = None):
    # 実際の`gh`が実リポジトリのラベルを作らないよう、常に偽ghをPATH先頭に置く。
    import os

    fake_bin = _install_fake_gh(new_root.parent)
    full_env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "FAKE_GH_LOG": str(new_root.parent / "gh.log"),
        **(env or {}),
    }
    return subprocess.run(
        [str(new_root / "scripts" / "migrate.sh"), *args],
        capture_output=True,
        text=True,
        env=full_env,
    )


def _gh_log(new_root: Path) -> list[str]:
    log = new_root.parent / "gh.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_migrate_copies_config_and_env_but_not_logs_by_default(tmp_path: Path) -> None:
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root))

    assert result.returncode == 0, result.stderr
    assert (new_root / "config" / "projects.yaml").read_text(encoding="utf-8") == (
        old_root / "config" / "projects.yaml"
    ).read_text(encoding="utf-8")
    assert (new_root / "config" / "sessions.json").exists()
    assert (new_root / ".env").exists()
    assert (new_root / "config" / "usage.db").exists()
    assert not (new_root / "logs").exists()


def test_migrate_with_logs_flag_copies_logs(tmp_path: Path) -> None:
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root), "--with-logs")

    assert result.returncode == 0, result.stderr
    assert (new_root / "logs" / "nosetech-project-a" / "run.log").exists()


def test_migrate_skips_existing_files_without_force(tmp_path: Path) -> None:
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)
    (new_root / "config" / "projects.yaml").write_text("projects: []\n", encoding="utf-8")

    result = _run_migrate(new_root, str(old_root))

    assert result.returncode == 0, result.stderr
    assert (new_root / "config" / "projects.yaml").read_text(encoding="utf-8") == "projects: []\n"


def test_migrate_force_backs_up_existing_file_before_overwrite(tmp_path: Path) -> None:
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)
    (new_root / "config" / "projects.yaml").write_text("projects: []\n", encoding="utf-8")

    result = _run_migrate(new_root, str(old_root), "--force")

    assert result.returncode == 0, result.stderr
    assert (new_root / "config" / "projects.yaml").read_text(encoding="utf-8") != "projects: []\n"
    backups = list((new_root / "config").glob("projects.yaml.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "projects: []\n"


def test_migrate_rejects_invalid_sessions_json(tmp_path: Path) -> None:
    old_root = _make_old_root(tmp_path)
    (old_root / "config" / "sessions.json").write_text("{not valid json", encoding="utf-8")
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root))

    assert result.returncode != 0
    assert not (new_root / "config" / "sessions.json").exists()


def test_migrate_aborts_on_incompatible_usage_db_schema_version(tmp_path: Path) -> None:
    old_root = _make_old_root(tmp_path)
    with sqlite3.connect(old_root / "config" / "usage.db") as conn:
        conn.execute("PRAGMA user_version = 999")
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root))

    assert result.returncode != 0
    assert not (new_root / "config" / "usage.db").exists()
    # usage.dbより前段の項目（projects.yaml等）は失敗と無関係に移行済みであること
    assert (new_root / "config" / "projects.yaml").exists()


def test_migrate_copies_usage_db_from_previous_schema_version(tmp_path: Path) -> None:
    """issue #86: 直前リリースのSCHEMA_VERSION(1)のDBもコピー可能であることを確認する。

    新バージョンのusage_store.py側で初回接続時に自動でEXPECTED_USAGE_DB_SCHEMA_VERSION
    へ引き上げられるため、EXPECTED_USAGE_DB_SCHEMA_VERSIONと完全一致しない
    バージョンでも、対応済みバージョンの範囲内であればコピー自体は成功する。
    """
    old_root = _make_old_root(tmp_path)
    with sqlite3.connect(old_root / "config" / "usage.db") as conn:
        conn.execute("PRAGMA user_version = 1")
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root))

    assert result.returncode == 0, result.stderr
    assert (new_root / "config" / "usage.db").exists()


def test_migrate_rejects_same_source_and_destination(tmp_path: Path) -> None:
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(new_root))

    assert result.returncode != 0


@pytest.mark.parametrize(
    "missing",
    [
        "config/projects.yaml",
        "config/sessions.json",
        ".env",
        "config/usage.db",
        *(f"config/{name}" for name in EXTRA_STATE_FILES),
    ],
)
def test_migrate_skips_files_missing_from_old_root(tmp_path: Path, missing: str) -> None:
    old_root = _make_old_root(tmp_path)
    (old_root / missing).unlink()
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root))

    assert result.returncode == 0, result.stderr
    assert not (new_root / missing).exists()


@pytest.mark.parametrize("name", list(EXTRA_STATE_FILES))
def test_migrate_copies_dashboard_state_files(tmp_path: Path, name: str) -> None:
    # issue #358: 定型文等のconfig/配下の状態ファイルも引き継ぐ。
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root))

    assert result.returncode == 0, result.stderr
    assert (new_root / "config" / name).read_text(encoding="utf-8") == EXTRA_STATE_FILES[name]


@pytest.mark.parametrize("name", list(EXTRA_STATE_FILES))
def test_migrate_skips_existing_dashboard_state_file_without_force(
    tmp_path: Path, name: str
) -> None:
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)
    (new_root / "config" / name).write_text("existing\n", encoding="utf-8")

    result = _run_migrate(new_root, str(old_root))

    assert result.returncode == 0, result.stderr
    assert (new_root / "config" / name).read_text(encoding="utf-8") == "existing\n"
    assert not list((new_root / "config").glob(f"{name}.bak-*"))


@pytest.mark.parametrize("name", list(EXTRA_STATE_FILES))
def test_migrate_force_backs_up_existing_dashboard_state_file(tmp_path: Path, name: str) -> None:
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)
    (new_root / "config" / name).write_text("existing\n", encoding="utf-8")

    result = _run_migrate(new_root, str(old_root), "--force")

    assert result.returncode == 0, result.stderr
    assert (new_root / "config" / name).read_text(encoding="utf-8") == EXTRA_STATE_FILES[name]
    backups = list((new_root / "config").glob(f"{name}.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "existing\n"


@pytest.mark.parametrize(
    ("name", "broken"),
    [
        ("snippets.yaml", "snippets: [unclosed\n"),
        ("prompts.yaml", "prompts: [unclosed\n"),
        ("litellm_config.yaml", "model_list: [unclosed\n"),
        ("execution_overrides.json", "{not valid json"),
    ],
)
def test_migrate_rejects_invalid_dashboard_state_file(
    tmp_path: Path, name: str, broken: str
) -> None:
    old_root = _make_old_root(tmp_path)
    (old_root / "config" / name).write_text(broken, encoding="utf-8")
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root))

    assert result.returncode != 0
    assert not (new_root / "config" / name).exists()
    assert f"config/{name}" in result.stderr
    # 検証はコピー前にまとめて行うため、他のファイルも一切コピーされない。
    assert not (new_root / "config" / "projects.yaml").exists()
    assert not (new_root / ".env").exists()


def test_migrate_does_not_copy_plan_jobs(tmp_path: Path) -> None:
    # 未承認の計画ジョブ（issue #299）は一時データのため引き継がない。
    old_root = _make_old_root(tmp_path)
    (old_root / "config" / "plan_jobs.json").write_text("[]", encoding="utf-8")
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root))

    assert result.returncode == 0, result.stderr
    assert not (new_root / "config" / "plan_jobs.json").exists()


# issue #288: 移行後、projects.yamlの全リポジトリへinbox用ラベル（不足分のみ）を作成する。
def test_migrate_creates_missing_inbox_labels_only(tmp_path: Path) -> None:
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root), env={"FAKE_GH_EXISTING": "bug enhancement"})

    assert result.returncode == 0, result.stderr
    creates = [line for line in _gh_log(new_root) if line.startswith("label create")]
    assert [c.split()[4] for c in creates] == ["inbox", "other"]
    assert all("--repo nosetech/project-a" in c for c in creates)
    assert "警告" not in result.stderr


def test_migrate_label_step_is_idempotent_when_all_labels_exist(tmp_path: Path) -> None:
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(
        new_root, str(old_root), env={"FAKE_GH_EXISTING": "inbox bug enhancement other"}
    )

    assert result.returncode == 0, result.stderr
    assert not [line for line in _gh_log(new_root) if line.startswith("label create")]


def test_migrate_label_failure_warns_without_aborting_file_migration(tmp_path: Path) -> None:
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root), env={"FAKE_GH_FAIL_REPO": "project-a"})

    assert result.returncode == 0, result.stderr
    assert (new_root / "config" / "usage.db").exists()
    assert "失敗したリポジトリ: nosetech/project-a" in result.stderr
    assert "gh label create" in result.stderr


def test_migrate_unauthenticated_gh_warns_and_continues(tmp_path: Path) -> None:
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root), env={"FAKE_GH_UNAUTH": "1"})

    assert result.returncode == 0, result.stderr
    assert (new_root / "config" / "projects.yaml").exists()
    assert "未認証" in result.stderr
    assert not [line for line in _gh_log(new_root) if line.startswith("label")]


def test_migrate_skip_labels_option(tmp_path: Path) -> None:
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)

    result = _run_migrate(new_root, str(old_root), "--skip-labels")

    assert result.returncode == 0, result.stderr
    assert _gh_log(new_root) == []


def test_migrate_labels_target_existing_destination_projects_yaml(tmp_path: Path) -> None:
    # --force無しでコピーがスキップされた場合は、移行先の既存projects.yamlを対象にする。
    old_root = _make_old_root(tmp_path)
    new_root = _make_new_root(tmp_path)
    (new_root / "config" / "projects.yaml").write_text(
        "projects:\n  - repo: nosetech/dest-only\n    worktree_path: /tmp/x\n", encoding="utf-8"
    )

    result = _run_migrate(new_root, str(old_root), env={"FAKE_GH_EXISTING": "inbox"})

    assert result.returncode == 0, result.stderr
    creates = [line for line in _gh_log(new_root) if line.startswith("label create")]
    assert creates and all("--repo nosetech/dest-only" in c for c in creates)
