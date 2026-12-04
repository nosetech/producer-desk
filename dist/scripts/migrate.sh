#!/bin/bash
# 旧バージョンの展開先ディレクトリから、tarballに含まれないユーザー固有の
# 状態ファイル（config/projects.yaml・config/usage.db・config/sessions.json・
# config/snippets.yaml・config/prompts.yaml・config/execution_overrides.json・
# config/litellm_config.yaml・.env・logs/）を新バージョンの展開先ディレクトリ
# （このスクリプトが置かれているscripts/の1階層上）へ引き継ぐマイグレーション
# ツール（issue #155、issue #358で定型文等を追加）。
#
# 使い方:
#   cd <新バージョンの展開先ディレクトリ>
#   ./scripts/migrate.sh <旧バージョンの展開先ディレクトリ> [--with-logs] [--force] [--skip-labels]
#
#   <旧バージョンの展開先ディレクトリ>  移行元。tarball展開直後の、config/・
#                                     .env・logs/等を含むディレクトリ
#   --with-logs                     logs/ ディレクトリも合わせてコピーする
#                                    （省略時は対象外。必須ではない実行ログの
#                                    ため既定ではコピーしない）
#   --force                         新バージョン側に同名ファイルが既に存在する
#                                    場合、既存ファイルを<file>.bak-<timestamp>
#                                    にリネームしてから上書きする（省略時は
#                                    スキップし警告のみ表示、何度実行しても安全）
#
# 対象ファイルと扱い:
#   config/projects.yaml   対象プロジェクト設定。コピー前にPyYAMLでYAMLとして
#                          パース可能か検証する（python3にPyYAMLが無い環境では
#                          検証をスキップする旨を表示した上でコピーする）
#   config/sessions.json   issueごとのClaude CodeセッションID。コピー前にJSONと
#                          してパース可能か検証する（python3標準ライブラリのみ
#                          使用）
#   config/usage.db        利用量・コスト記録。`sqlite3 .backup`でオンライン
#                          バックアップとしてコピーする（新旧プロセスが並行
#                          稼働していても不整合なコピーを作らない）。コピー前に
#                          `PRAGMA user_version`を本スクリプトが期待するスキーマ
#                          バージョン（EXPECTED_USAGE_DB_SCHEMA_VERSION、
#                          orchestrator/orchestrator/usage_store.pyの
#                          SCHEMA_VERSIONと同じ値を保持）が対応する範囲かを
#                          確認し、対応外の場合は自動移行が未対応であるとして
#                          エラーで停止する。user_version未設定(0)の場合は、
#                          スキーマバージョン管理導入（issue #155）より前に
#                          作成されたDBとみなしそのままコピーしてよい。0より
#                          新しく現在のSCHEMA_VERSIONより古いバージョンも、
#                          コピー後に新バージョンのorchestratorが初回接続時に
#                          自動で引き上げるため、それが非破壊的な変更である限り
#                          コピー可能とする（issue #86でversion 1→2を対応）
#   config/snippets.yaml   ダッシュボードで管理する定型文（issue #323）。
#                          projects.yamlと同様にPyYAMLでパース可能か検証する
#   config/prompts.yaml    ダッシュボードで編集したプロンプトの上書き分
#                          （issue #149）。projects.yamlと同様に検証する
#   config/execution_overrides.json
#                          issueごとの実行手段の都度上書き指定（issue #176）。
#                          sessions.jsonと同様にJSONとして検証する
#   config/litellm_config.yaml
#                          LiteLLM Proxyの設定（利用者がexampleから作成）。
#                          projects.yamlと同様に検証する
#   .env                    ユーザー設定（SLACK_WEBHOOK_URL等）
#   logs/                   Agent Runner実行ログ等（--with-logs指定時のみ）
#
# config/plan_jobs.json（AI計画ジョブ、issue #299）は、承認または破棄されるまでの
# 一時データのため対象外とする（未承認の計画は旧バージョンで承認・破棄してから
# 移行する。docs/basic-design.md「バージョンアップ時のユーザー状態ファイル移行」参照）。
#
# ファイル移行の後に、新バージョンの config/projects.yaml に載っている全リポジトリへ、
# inbox機能（issue #288）が使うラベル（inbox / bug / enhancement / other）のうち
# 不足しているものだけを作成する（冪等。既存ラベルはスキップするため何度実行しても
# 安全）。移行先の既存 projects.yaml（--force無しでコピーがスキップされた場合を含む）を
# 対象にする。gh未導入・未認証・権限不足・リポジトリ到達不可でもファイル移行の成否には
# 影響させず、警告を出して続行し、失敗したリポジトリと手動実行手順を最後にまとめて表示する。
# スキップするには --skip-labels を指定する。
#
# 非スコープ: 旧ディレクトリの削除・アーカイブは行わない（移行後も旧ディレクトリは
# 変更せず残す。新バージョンの動作確認が済むまで旧バージョンを併用できるように
# するため、削除するかどうかは利用者の判断に委ねる）。新バージョン側の起動
# （bin/start.sh）は移行後に利用者自身が行う。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NEW_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# orchestrator/orchestrator/usage_store.py の SCHEMA_VERSION と同じ値を保つこと。
# 一致しない値のままリリースすると、実際にはコピー不可能なスキーマ変更後の
# usage.dbを誤って「コピー可能」と判定してしまう。
# issue #86でlocal_llm_usage_reportsテーブルを追加したためversion 2へ更新。
EXPECTED_USAGE_DB_SCHEMA_VERSION=2

log() {
    echo "[migrate] $*"
}

err() {
    echo "[migrate] $*" >&2
}

usage() {
    cat <<EOF
使い方: $(basename "$0") <旧バージョンの展開先ディレクトリ> [--with-logs] [--force] [--skip-labels]

  <旧バージョンの展開先ディレクトリ>  移行元ディレクトリ（config/・.env・logs/
                                    等を含む、tarball展開直後のルート）
  --with-logs                      logs/ ディレクトリも合わせてコピーする
  --force                          新バージョン側の既存ファイルをバックアップの上
                                    上書きする（省略時はスキップ）
  --skip-labels                    対象リポジトリへのinbox用ラベル作成を行わない
EOF
}

if [ "$#" -lt 1 ]; then
    usage
    exit 1
fi

OLD_ROOT_ARG="$1"
shift

WITH_LOGS=0
FORCE=0
SKIP_LABELS=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --with-logs)
            WITH_LOGS=1
            ;;
        --force)
            FORCE=1
            ;;
        --skip-labels)
            SKIP_LABELS=1
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            err "不明なオプション: $1"
            usage
            exit 1
            ;;
    esac
    shift
done

if [ ! -d "${OLD_ROOT_ARG}" ]; then
    err "旧バージョンの展開先ディレクトリが見つかりません: ${OLD_ROOT_ARG}"
    exit 1
fi
OLD_ROOT="$(cd "${OLD_ROOT_ARG}" && pwd)"

if [ "${OLD_ROOT}" = "${NEW_ROOT}" ]; then
    err "旧バージョンと新バージョンの展開先ディレクトリが同一です: ${OLD_ROOT}"
    exit 1
fi

log "移行元: ${OLD_ROOT}"
log "移行先: ${NEW_ROOT}"

# ファイルを1件コピーする。新バージョン側に既に存在する場合は、FORCE次第で
# スキップ、またはタイムスタンプ付きでバックアップした上で上書きする。
copy_file() {
    local src="$1"
    local dst="$2"
    local label="$3"

    if [ ! -f "${src}" ]; then
        log "スキップ: ${label}（移行元に存在しません: ${src}）"
        return 0
    fi

    if [ -f "${dst}" ]; then
        if [ "${FORCE}" -ne 1 ]; then
            log "スキップ: ${label}（移行先に既に存在します。上書きする場合は --force を指定: ${dst}）"
            return 0
        fi
        local backup="${dst}.bak-$(date +%Y%m%d-%H%M%S)"
        mv "${dst}" "${backup}"
        log "移行先の既存ファイルをバックアップ: ${backup}"
    fi

    mkdir -p "$(dirname "${dst}")"
    cp "${src}" "${dst}"
    log "コピー完了: ${label} -> ${dst}"
}

# 移行元のYAMLファイルがPyYAMLでパース可能か検証する（移行元に無ければ何もしない）。
# python3にPyYAMLが無い環境では検証をスキップする旨を表示して通す。不正な場合は
# 移行を中止する。
validate_yaml() {
    local src="$1"
    local label="$2"
    [ -f "${src}" ] || return 0
    if command -v python3 >/dev/null 2>&1 && python3 -c "import yaml" >/dev/null 2>&1; then
        if ! python3 -c "import sys, yaml; yaml.safe_load(open(sys.argv[1], encoding='utf-8'))" "${src}"; then
            err "${label} のYAML検証に失敗しました。移行を中止します: ${src}"
            exit 1
        fi
    else
        log "警告: python3のPyYAMLが見つからないため ${label} の検証をスキップします"
    fi
}

# 移行元のJSONファイルがパース可能か検証する（移行元に無ければ何もしない）。
# python3標準ライブラリのみ使用し、python3が無い・不正な場合は移行を中止する。
validate_json() {
    local src="$1"
    local label="$2"
    [ -f "${src}" ] || return 0
    if ! command -v python3 >/dev/null 2>&1; then
        err "python3が見つかりません。${label}の検証にはpython3が必要です"
        exit 1
    fi
    if ! python3 -c "import json, sys; json.load(open(sys.argv[1], encoding='utf-8'))" "${src}"; then
        err "${label} のJSON検証に失敗しました。移行を中止します: ${src}"
        exit 1
    fi
}

# ダッシュボード等で作成・編集されるconfig/配下の状態ファイル（issue #358）。
# 定型文（issue #323）・プロンプト上書き（issue #149）・LiteLLM Proxy設定はYAML、
# issueごとの実行手段の都度上書き（issue #176）はJSON。
EXTRA_YAML_FILES=(snippets.yaml prompts.yaml litellm_config.yaml)
EXTRA_JSON_FILES=(execution_overrides.json)

# YAML/JSONの検証はコピーより前にまとめて行い、1つでも不正なら何もコピーせずに
# 中止する（途中まで移行された状態で止まらないようにするため）。
validate_yaml "${OLD_ROOT}/config/projects.yaml" "config/projects.yaml"
validate_json "${OLD_ROOT}/config/sessions.json" "config/sessions.json"
for name in "${EXTRA_YAML_FILES[@]}"; do
    validate_yaml "${OLD_ROOT}/config/${name}" "config/${name}"
done
for name in "${EXTRA_JSON_FILES[@]}"; do
    validate_json "${OLD_ROOT}/config/${name}" "config/${name}"
done

# --- config/projects.yaml ---
PROJECTS_SRC="${OLD_ROOT}/config/projects.yaml"
PROJECTS_DST="${NEW_ROOT}/config/projects.yaml"
copy_file "${PROJECTS_SRC}" "${PROJECTS_DST}" "config/projects.yaml"

# --- config/sessions.json ---
SESSIONS_SRC="${OLD_ROOT}/config/sessions.json"
SESSIONS_DST="${NEW_ROOT}/config/sessions.json"
copy_file "${SESSIONS_SRC}" "${SESSIONS_DST}" "config/sessions.json"

# --- config/usage.db ---
USAGE_DB_SRC="${OLD_ROOT}/config/usage.db"
USAGE_DB_DST="${NEW_ROOT}/config/usage.db"
if [ -f "${USAGE_DB_SRC}" ]; then
    if ! command -v sqlite3 >/dev/null 2>&1; then
        err "sqlite3コマンドが見つかりません。config/usage.dbの移行には sqlite3 が必要です"
        exit 1
    fi

    # 0/1/2いずれも、コピー後に新バージョンのorchestrator（usage_store.py
    # _connect()）が初回接続時に自動でEXPECTED_USAGE_DB_SCHEMA_VERSIONへ
    # 引き上げる（version 1→2はissue #86でlocal_llm_usage_reportsテーブルを
    # 追加しただけで、既存列の変更を伴わないデータ移行不要な変更のため）。
    # このスクリプト自体はファイルコピーのみでスキーマ変換は行わないため、
    # 新コードが自動移行できないバージョンのみを拒否する。将来usage_store.py
    # の_connect()に非破壊的な自動移行を追加した場合は、ここにも同じ
    # バージョンを追加すること。データ移行が必要な変更を加える場合は、
    # その時点で自動アップグレード自体を見直すこと。
    SRC_SCHEMA_VERSION="$(sqlite3 "${USAGE_DB_SRC}" 'PRAGMA user_version;')"
    case "${SRC_SCHEMA_VERSION}" in
        0|1|2) ;;
        *)
            err "config/usage.db のスキーマバージョン(${SRC_SCHEMA_VERSION})が、本スクリプトが対応するバージョン(${EXPECTED_USAGE_DB_SCHEMA_VERSION})と一致しません。"
            err "このバージョン間の自動移行には対応していません。手動での移行、または対応するバージョンのmigrate.shを使ってください。"
            exit 1
            ;;
    esac

    if [ -f "${USAGE_DB_DST}" ]; then
        if [ "${FORCE}" -ne 1 ]; then
            log "スキップ: config/usage.db（移行先に既に存在します。上書きする場合は --force を指定: ${USAGE_DB_DST}）"
        else
            backup="${USAGE_DB_DST}.bak-$(date +%Y%m%d-%H%M%S)"
            mv "${USAGE_DB_DST}" "${backup}"
            log "移行先の既存ファイルをバックアップ: ${backup}"
            mkdir -p "$(dirname "${USAGE_DB_DST}")"
            sqlite3 "${USAGE_DB_SRC}" ".backup '${USAGE_DB_DST}'"
            log "コピー完了: config/usage.db -> ${USAGE_DB_DST}"
        fi
    else
        mkdir -p "$(dirname "${USAGE_DB_DST}")"
        sqlite3 "${USAGE_DB_SRC}" ".backup '${USAGE_DB_DST}'"
        log "コピー完了: config/usage.db -> ${USAGE_DB_DST}"
    fi
else
    log "スキップ: config/usage.db（移行元に存在しません: ${USAGE_DB_SRC}）"
fi

# --- .env ---
copy_file "${OLD_ROOT}/.env" "${NEW_ROOT}/.env" ".env"

# --- ダッシュボード等で作成・編集されるconfig/配下の状態ファイル（issue #358） ---
# 検証は冒頭でまとめて実施済み。
for name in "${EXTRA_YAML_FILES[@]}" "${EXTRA_JSON_FILES[@]}"; do
    copy_file "${OLD_ROOT}/config/${name}" "${NEW_ROOT}/config/${name}" "config/${name}"
done

# --- logs/ ---
if [ "${WITH_LOGS}" -eq 1 ]; then
    LOGS_SRC="${OLD_ROOT}/logs"
    LOGS_DST="${NEW_ROOT}/logs"
    if [ -d "${LOGS_SRC}" ]; then
        mkdir -p "${LOGS_DST}"
        cp -R "${LOGS_SRC}/." "${LOGS_DST}/"
        log "コピー完了: logs/ -> ${LOGS_DST}/"
    else
        log "スキップ: logs/（移行元に存在しません: ${LOGS_SRC}）"
    fi
else
    log "スキップ: logs/（--with-logs 未指定）"
fi

# --- 対象リポジトリのinbox用ラベル作成（issue #288） ---
# 名前・色・説明は orchestrator/orchestrator/labels.py の INBOX_LABEL_DEFS および
# dist/scripts/add_project.sh と同じ値を使う（どれかを変更したら全て更新すること）。
INBOX_LABEL_NAMES=("inbox" "bug" "enhancement" "other")
INBOX_LABEL_COLORS=("c5def5" "d73a4a" "a2eeef" "ededed")
INBOX_LABEL_DESCRIPTIONS=(
    "未計画のメモ（producer-desk inbox）"
    "Something isn't working"
    "New feature or request"
    "その他（producer-desk inbox）"
)

# 1リポジトリの不足ラベルを作成する。1つでも失敗したら非0を返す（呼び出し側で警告）。
ensure_inbox_labels() {
    local repo="$1"
    local existing
    if ! existing="$(gh label list --repo "${repo}" --limit 500 --json name -q '.[].name' 2>/dev/null)"; then
        return 1
    fi
    local rc=0 i name
    for i in "${!INBOX_LABEL_NAMES[@]}"; do
        name="${INBOX_LABEL_NAMES[$i]}"
        if grep -Fxq -- "${name}" <<<"${existing}"; then
            log "ラベル '${name}' は既に存在するためスキップします（${repo}）"
        elif gh label create --repo "${repo}" "${name}" \
            --color "${INBOX_LABEL_COLORS[$i]}" --description "${INBOX_LABEL_DESCRIPTIONS[$i]}" >/dev/null 2>&1; then
            log "ラベル '${name}' を作成しました（${repo}）"
        else
            rc=1
        fi
    done
    return "${rc}"
}

LABEL_FAILED_REPOS=()
LABEL_WARNING=""
if [ "${SKIP_LABELS}" -eq 1 ]; then
    log "スキップ: inbox用ラベルの作成（--skip-labels 指定）"
elif [ ! -f "${PROJECTS_DST}" ]; then
    log "スキップ: inbox用ラベルの作成（移行先に config/projects.yaml がありません）"
elif ! command -v gh >/dev/null 2>&1; then
    LABEL_WARNING="ghコマンドが見つからないため、inbox用ラベルを作成できませんでした"
elif ! gh auth status >/dev/null 2>&1; then
    LABEL_WARNING="ghが未認証のため、inbox用ラベルを作成できませんでした（gh auth login が必要です）"
else
    TARGET_REPOS=()
    while IFS= read -r line; do
        [ -n "${line}" ] && TARGET_REPOS+=("${line}")
    done < <(sed -n -E 's/^[[:space:]]*-?[[:space:]]*repo:[[:space:]]*["'"'"']?([^"'"'"'[:space:]#]+).*/\1/p' "${PROJECTS_DST}")
    if [ "${#TARGET_REPOS[@]}" -eq 0 ]; then
        log "スキップ: inbox用ラベルの作成（config/projects.yaml にリポジトリがありません）"
    fi
    for repo in "${TARGET_REPOS[@]+"${TARGET_REPOS[@]}"}"; do
        if ! ensure_inbox_labels "${repo}"; then
            LABEL_FAILED_REPOS+=("${repo}")
        fi
    done
fi

log "移行が完了しました。${NEW_ROOT} で ./bin/start.sh を実行し、ダッシュボードでプロジェクト・利用量履歴・定型文が引き継がれていることを確認してください。"

if [ -n "${LABEL_WARNING}" ] || [ "${#LABEL_FAILED_REPOS[@]}" -gt 0 ]; then
    err "警告: inbox用ラベルの作成が完了していません（ファイルの移行自体は成功しています）。"
    [ -n "${LABEL_WARNING}" ] && err "  ${LABEL_WARNING}"
    for repo in "${LABEL_FAILED_REPOS[@]+"${LABEL_FAILED_REPOS[@]}"}"; do
        err "  失敗したリポジトリ: ${repo}"
    done
    err "  gh を認証・権限確認のうえ、再度 ./scripts/migrate.sh <旧ディレクトリ> を実行するか、"
    err "  各リポジトリで gh label create inbox / bug / enhancement / other を手動実行してください（既存はスキップされ冪等です）。"
fi
