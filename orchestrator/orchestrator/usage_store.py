"""Agent Runner実行結果の利用量（トークン数・コスト・リミット到達）の永続化・集計。

仕様: docs/basic-design.md 2-2「利用量・リミットモニター」、issue #60

正確な利用率(%)（セッション5時間枠・週間上限に対する消費率）はAgent Runnerの
実行結果（`claude -p ... --output-format stream-json --verbose`のNDJSON出力から
取り出した最後の`"type":"result"`イベント）からは取得できないため、実行の
たびに得られる `usage.*` / `modelUsage.*` / `total_cost_usd` を`config/usage.db`
（.gitignore対象、コミットしない）にSQLiteで記録し、「日単位の使用量」として
モデル別に集計・表示する方式に転換した。

`duration_seconds` はOllama REST APIの`total_duration`相当（秒）。MCP
`ollama-client`経由の呼び出しではメトリクスが取得できないため、`orchestrator/
orchestrator/ollama_bench.py`（`ollama-bench` CLI、Ollama REST APIを直接呼び
出す。手動ベンチマークとAgent Runner本番経路のローカルLLM生成呼び出しの両方
から使われる。issue #107）からのみ値が入る。Claude Code実行分の記録では常に
`None`になる。

`local_llm_usage_reports`テーブルは、上記の実測値とは別に「補助タスクで
ローカルLLMを使ったか（使わなかったか）」というAgent Runner自身の自己申告を
記録する（issue #86）。Agent Runnerが最終応答に埋め込む機械可読マーカーを
`agent_runner.py`側でパースし、本モジュールの`record_local_llm_usage_report`
経由で書き込む。
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from orchestrator.config import REPO_ROOT
from orchestrator.timezone import JST as _JST

DEFAULT_USAGE_DB_PATH = REPO_ROOT / "config" / "usage.db"

# 利用量の日次集計はJST（Asia/Tokyo）基準で行う。record_usage()が保存する
# recorded_at自体はUTCのまま（絶対時刻として一意）だが、daily_model_usage()の
# 「本日」判定・日付グルーピングはJSTへ変換してから行う（issue #71。JST定義
# 自体はログ出力設計（logging_config.py・agent_runner.py）と共有するため
# orchestrator/timezone.py に切り出した。issue #114）。

# リミット到達時、`result`の自由文（例: "You've hit your session limit ·
# resets 1pm (Asia/Tokyo)"）から解除予定時刻の記述部分を抜き出す。
# 構造化フィールドではないため、パース失敗時は生の文字列をそのまま保存する
# フォールバックを`parse_limit_reset_text`呼び出し側で行う。
_LIMIT_RESET_PATTERN = re.compile(r"resets?\s+.+$", re.IGNORECASE)

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS usage_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    repo TEXT NOT NULL,
    issue_number INTEGER NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_creation_input_tokens INTEGER NOT NULL,
    cache_read_input_tokens INTEGER NOT NULL,
    total_cost_usd REAL,
    is_error INTEGER NOT NULL,
    api_error_status INTEGER,
    error_message TEXT,
    limit_reset_text TEXT,
    duration_seconds REAL
)
"""

# issue #86: Agent Runnerが補助タスクでローカルLLMを使ったかどうかの自己申告
# （issueコメントの機械可読マーカー）を記録するテーブル。`usage_records`とは
# 目的が異なる（トークン数の実測ではなく「使ったかどうか」の自己申告）ため、
# 既存テーブルへの列追加ではなく別テーブルとする。
_CREATE_LOCAL_LLM_USAGE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS local_llm_usage_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    repo TEXT NOT NULL,
    issue_number INTEGER NOT NULL,
    used INTEGER NOT NULL,
    model TEXT,
    task_type TEXT,
    note_or_reason TEXT
)
"""

# config/usage.dbのスキーマバージョン（SQLiteの`PRAGMA user_version`で管理）。
# 将来テーブル定義を変更する場合はこの値をインクリメントし、_connect()に
# 旧バージョンからの変換ロジックを追加する。配布パッケージのバージョンアップ時に
# 状態ファイルを引き継ぐ dist/scripts/migrate.sh は、コピー可否の判定にこの値と
# 同じ値（EXPECTED_USAGE_DB_SCHEMA_VERSION）を独立に保持しているため、この値を
# 変更する際は同スクリプトも合わせて更新すること（issue #155）。
# issue #86でlocal_llm_usage_reportsテーブルを追加したためversion 2へ更新。
SCHEMA_VERSION = 2


@dataclass
class UsageRecord:
    repo: str
    issue_number: int
    model: str
    input_tokens: int
    output_tokens: int
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    total_cost_usd: float | None = None
    is_error: bool = False
    api_error_status: int | None = None
    error_message: str | None = None
    limit_reset_text: str | None = None
    duration_seconds: float | None = None  # Ollama REST APIの`total_duration`相当（秒）
    recorded_at: str | None = None  # 未指定時はrecord_usage呼び出し時刻を使う


@dataclass
class DailyModelUsage:
    date: str
    model: str
    input_tokens: int
    output_tokens: int
    total_cost_usd: float


@dataclass
class LimitStatus:
    repo: str
    issue_number: int
    recorded_at: str
    api_error_status: int | None
    error_message: str
    reset_at_text: str | None


@dataclass
class LocalLlmUsageReport:
    repo: str
    issue_number: int
    used: bool
    model: str | None = None
    task_type: str | None = None
    note_or_reason: str | None = None
    recorded_at: str | None = None  # 未指定時はrecord_local_llm_usage_report呼び出し時刻を使う


@dataclass
class LocalLlmUsageSummary:
    used: bool
    model: str | None
    task_type: str | None
    count: int


RecordUsageFn = Callable[..., None]
RecordLocalLlmUsageReportFn = Callable[..., None]


def parse_limit_reset_text(message: str) -> str | None:
    match = _LIMIT_RESET_PATTERN.search(message)
    return match.group(0).strip() if match else None


# issue #331: `parse_limit_reset_text`が抜き出した記述を絶対時刻へ変換するための書式。
# 実ログ（`logs/<repo>/*.log`の`result`・usage.dbの`limit_reset_text`）で確認できた文言は
# `resets 1pm (Asia/Tokyo)` / `resets 6:30pm (Asia/Tokyo)` / `resets 1:20pm (Asia/Tokyo)` /
# `resets 1am (Asia/Tokyo)`。週間リミット等で日付が付く場合の`resets Nov 28, 3pm (...)`・
# `resets Nov 28 at 3pm`、24時間表記の`resets 13:00`も受け付ける。
_LIMIT_RESET_AT_PATTERN = re.compile(
    r"resets?\s+"
    r"(?:(?P<month>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?"
    r"(?:\s*\((?P<tz>[^)]+)\))?",
    re.IGNORECASE,
)

_MONTHS = {
    name: index
    for index, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        start=1,
    )
    for name in names
}


def parse_limit_reset_at(text: str | None, recorded_at: datetime) -> datetime | None:
    """解除予定時刻の記述（例: `resets 1pm (Asia/Tokyo)`）をタイムゾーン付きの絶対時刻にする。

    - 時刻のみの場合は、`recorded_at`（記録時刻、タイムゾーン付き）以降で最初にその
      時刻になる日時とする
    - 日付付きの場合は`recorded_at`の年とし、それが記録時刻より1日以上前になる場合
      （年またぎ）は翌年とする
    - 括弧内のタイムゾーン名は`zoneinfo`で解決し、無いときはJSTとみなす
    - 変換できない（書式不明・解決できないタイムゾーン名・存在しない日時・am/pmも分も無く
      12時間表記か24時間表記か判別できない）場合は`None`を返す。推測で時刻を補わない
      （呼び出し側は自動再開せず従来どおり判断待ちに残す。issue #331）
    """
    if not text:
        return None
    match = _LIMIT_RESET_AT_PATTERN.search(text)
    if match is None:
        return None

    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    ampm = (match.group("ampm") or "").lower()
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    elif match.group("minute") is None:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None

    tz_name = match.group("tz")
    zone: tzinfo
    if tz_name:
        try:
            zone = ZoneInfo(tz_name.strip())
        except (ZoneInfoNotFoundError, ValueError):
            return None
    else:
        zone = _JST

    base = recorded_at.astimezone(zone)
    month_name = match.group("month")
    try:
        if month_name:
            month = _MONTHS.get(month_name.lower())
            if month is None:
                return None
            day = int(match.group("day"))
            candidate = datetime(base.year, month, day, hour, minute, tzinfo=zone)
            if candidate < base - timedelta(days=1):
                candidate = candidate.replace(year=base.year + 1)
            return candidate
        candidate = datetime(base.year, base.month, base.day, hour, minute, tzinfo=zone)
    except ValueError:
        return None
    if candidate <= base:
        candidate += timedelta(days=1)
    return candidate


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(_CREATE_TABLE_SQL)
    conn.execute(_CREATE_LOCAL_LLM_USAGE_TABLE_SQL)

    current_version = conn.execute("PRAGMA user_version").fetchone()[0]
    if current_version in (0, 1):
        # version 0: 新規作成時、またはスキーマバージョン管理導入（issue #155）より前に
        # 作成された既存DB。
        # version 1: local_llm_usage_reportsテーブル追加（issue #86、SCHEMA_VERSION 2）
        # より前に作成された既存DB。
        # いずれもusage_recordsの既存列定義自体は変更されておらず、上のCREATE TABLE
        # IF NOT EXISTSで新テーブルが追加されるだけのため、データ移行なしでそのまま
        # SCHEMA_VERSIONへ引き上げてよい。列削除・列型変更等、データ移行が必要な
        # 変更を将来加える場合はこの単純な引き上げでは済まないため、その時点で
        # 個別の変換ロジックに置き換えること。
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    elif current_version != SCHEMA_VERSION:
        raise RuntimeError(
            f"{db_path} のスキーマバージョン({current_version})が、現在のコードが"
            f"期待するバージョン({SCHEMA_VERSION})と一致しません。対応するバージョン"
            "の dist/scripts/migrate.sh を使うか、手動でスキーマを移行してください。"
        )
    return conn


def record_usage(
    records: Iterable[UsageRecord],
    *,
    db_path: Path = DEFAULT_USAGE_DB_PATH,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """実行結果から得られたモデル別利用量レコードを追記する。"""
    records = list(records)
    if not records:
        return

    timestamp = now().isoformat()
    with _connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO usage_records ("
            "recorded_at, repo, issue_number, model, input_tokens, output_tokens, "
            "cache_creation_input_tokens, cache_read_input_tokens, total_cost_usd, "
            "is_error, api_error_status, error_message, limit_reset_text, duration_seconds"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    record.recorded_at or timestamp,
                    record.repo,
                    record.issue_number,
                    record.model,
                    record.input_tokens,
                    record.output_tokens,
                    record.cache_creation_input_tokens,
                    record.cache_read_input_tokens,
                    record.total_cost_usd,
                    int(record.is_error),
                    record.api_error_status,
                    record.error_message,
                    record.limit_reset_text,
                    record.duration_seconds,
                )
                for record in records
            ],
        )


def daily_model_usage(
    *,
    db_path: Path = DEFAULT_USAGE_DB_PATH,
    days: int = 7,
    today: date | None = None,
) -> list[DailyModelUsage]:
    """過去`days`日分（当日含む）の日次・モデル別利用量集計を返す。

    エラー実行は、消費が記録されていない行だけを集計対象から除外する。記録値は
    その実行の分だけのため、エラー終了した実行の消費はここで数えないと以降の
    どの記録にも現れない（issue #375）。
    """
    today = today or datetime.now(_JST).date()
    since = (today - timedelta(days=days - 1)).isoformat()
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT substr(datetime(recorded_at, '+9 hours'), 1, 10) AS day, model, "
            "SUM(input_tokens), SUM(output_tokens), SUM(COALESCE(total_cost_usd, 0)) "
            "FROM usage_records "
            "WHERE substr(datetime(recorded_at, '+9 hours'), 1, 10) >= ? "
            "AND (is_error = 0 OR input_tokens > 0 OR output_tokens > 0 "
            "OR cache_creation_input_tokens > 0 OR cache_read_input_tokens > 0 "
            "OR total_cost_usd > 0) "
            "GROUP BY day, model "
            "ORDER BY day ASC, model ASC",
            (since,),
        ).fetchall()
    return [
        DailyModelUsage(
            date=row[0],
            model=row[1],
            input_tokens=row[2],
            output_tokens=row[3],
            total_cost_usd=row[4],
        )
        for row in rows
    ]


def record_local_llm_usage_report(
    report: LocalLlmUsageReport,
    *,
    db_path: Path = DEFAULT_USAGE_DB_PATH,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Agent Runnerによるローカルsystem LLM活用状況の自己申告を1件追記する。"""
    timestamp = report.recorded_at or now().isoformat()
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO local_llm_usage_reports ("
            "recorded_at, repo, issue_number, used, model, task_type, note_or_reason"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                timestamp,
                report.repo,
                report.issue_number,
                int(report.used),
                report.model,
                report.task_type,
                report.note_or_reason,
            ),
        )


def local_llm_usage_summary(
    *,
    db_path: Path = DEFAULT_USAGE_DB_PATH,
    days: int = 7,
    today: date | None = None,
) -> list[LocalLlmUsageSummary]:
    """過去`days`日分（当日含む）のローカルLLM活用状況を使用有無・モデル・タスク種別別に集計する。"""
    today = today or datetime.now(_JST).date()
    since = (today - timedelta(days=days - 1)).isoformat()
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT used, model, task_type, COUNT(*) "
            "FROM local_llm_usage_reports "
            "WHERE substr(datetime(recorded_at, '+9 hours'), 1, 10) >= ? "
            "GROUP BY used, model, task_type "
            "ORDER BY used DESC, model ASC, task_type ASC",
            (since,),
        ).fetchall()
    return [
        LocalLlmUsageSummary(used=bool(row[0]), model=row[1], task_type=row[2], count=row[3])
        for row in rows
    ]


def current_limit_status(*, db_path: Path = DEFAULT_USAGE_DB_PATH) -> LimitStatus | None:
    """直近の実行がリミット到達（429）で終わっている場合、その内容を返す。

    Anthropicアカウント側のセッション5時間枠・週間上限はプロジェクト横断の
    単一契約に紐づくため、リポジトリを問わず最新の1件のみを見る。次の実行が
    成功すればそれが最新レコードになるため、追加の状態管理をせずに解除を
    検知できる。
    """
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT repo, issue_number, recorded_at, is_error, api_error_status, "
            "error_message, limit_reset_text "
            "FROM usage_records ORDER BY recorded_at DESC, id DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return None

    repo, issue_number, recorded_at, is_error, api_error_status, error_message, limit_reset_text = (
        row
    )
    if not is_error or api_error_status != 429:
        return None

    return LimitStatus(
        repo=repo,
        issue_number=issue_number,
        recorded_at=recorded_at,
        api_error_status=api_error_status,
        error_message=error_message or "",
        reset_at_text=limit_reset_text,
    )
