# shellcheck shell=bash
# backend_start.sh / backend_stop.sh / frontend_start.sh / frontend_stop.sh
# （issue #326、thoth等から個別に起動・停止するためのスクリプト）が共有する処理。
# 直接実行せず`source`して使う。一括起動の bin/start.sh / bin/stop.sh は
# これらの個別スクリプトを順に呼び出すだけで、このファイルは直接参照しない
# （PIDファイル・ログパス・環境変数は一括・個別で共通）。
#
# 呼び出し側が事前に定義するもの:
#   SCRIPT_TAG   メッセージ先頭の[...]に出すスクリプト名（例: backend_start）
#   REPO_ROOT    リポジトリルートの絶対パス

ORCHESTRATOR_DIR="${REPO_ROOT}/orchestrator"
DASHBOARD_DIR="${REPO_ROOT}/dashboard"
LOG_DIR="${REPO_ROOT}/logs"

ORCHESTRATOR_PID_FILE="${LOG_DIR}/orchestrator.pid"
DASHBOARD_PID_FILE="${LOG_DIR}/dashboard.pid"
ORCHESTRATOR_LOG="${LOG_DIR}/orchestrator.log"
DASHBOARD_LOG="${LOG_DIR}/dashboard.log"
ORCHESTRATOR_FALLBACK_LOG="${LOG_DIR}/orchestrator.stderr.log"

log() {
    echo "[${SCRIPT_TAG}] $*"
}

err() {
    echo "[${SCRIPT_TAG}] $*" >&2
}

# orchestrator/.env・dashboard/.env を bin/start.sh と同じ順で読み込む。
load_dev_env() {
    if [ -f "${ORCHESTRATOR_DIR}/.env" ]; then
        log "orchestrator/.env を読み込みます"
        set -a
        # shellcheck disable=SC1091
        source "${ORCHESTRATOR_DIR}/.env"
        set +a
    fi
    if [ -f "${DASHBOARD_DIR}/.env" ]; then
        log "dashboard/.env を読み込みます"
        set -a
        # shellcheck disable=SC1091
        source "${DASHBOARD_DIR}/.env"
        set +a
    fi
}

# 標準入力を日次ローテーション付きで$1へ書き出すローテータ（bin/start.shと同じ）。
start_log_rotator() {
    cd "${ORCHESTRATOR_DIR}" || return 1
    exec nohup "${ORCHESTRATOR_PYTHON}" -m orchestrator.log_rotator --path "$1" >/dev/null 2>&1
}

# $1=名前 $2=PIDファイル $3=止めるためのスクリプト名。
# 起動中なら二重起動として失敗し、古いPIDファイルだけ残っている場合は削除する。
check_not_running() {
    local name="$1" pid_file="$2" stop_script="$3"
    if [ -f "${pid_file}" ]; then
        local pid
        pid="$(cat "${pid_file}")"
        if kill -0 "${pid}" 2>/dev/null; then
            err "${name} は既に起動中です（PID ${pid}）。先に ./bin/${stop_script} を実行してください。"
            exit 1
        fi
        err "${name} の古いPIDファイルを検出しました（PID ${pid} は存在しません）。削除して続行します。"
        rm -f "${pid_file}"
    fi
}

# SIGTERM→最大10秒待機→SIGKILL。PIDファイルが無い／プロセスが無い場合は失敗
# （bin/stop.shと同じ扱い）。
stop_process() {
    local name="$1" pid_file="$2"

    if [ ! -f "${pid_file}" ]; then
        err "${name} のPIDファイルが見つかりません（起動していない可能性があります）: ${pid_file}"
        return 1
    fi

    local pid
    pid="$(cat "${pid_file}")"
    if ! kill -0 "${pid}" 2>/dev/null; then
        err "${name} のプロセス（PID ${pid}）が見つかりません。PIDファイルを削除します。"
        rm -f "${pid_file}"
        return 1
    fi

    log "${name} を停止します（PID ${pid}）..."
    kill "${pid}"
    for _ in $(seq 1 20); do
        kill -0 "${pid}" 2>/dev/null || break
        sleep 0.5
    done
    if kill -0 "${pid}" 2>/dev/null; then
        err "${name}（PID ${pid}）が停止しなかったため強制終了します"
        kill -9 "${pid}" 2>/dev/null || true
    fi
    rm -f "${pid_file}"
    log "${name} を停止しました"
}

# dashboard（Next.js 15）の実行に必要なNode.jsの最低メジャーバージョン（issue #367）。
# dashboard/package.json の engines.node・.node-version・README等の記載と揃えること。
REQUIRED_NODE_MAJOR=20

# PATH上のnodeがREQUIRED_NODE_MAJOR以上か確認する。満たさない場合は、使われている
# nodeのパス・バージョンを示して非0を返す（npm run build 等で分かりにくいエラーに
# なるのを避けるため、ビルド・起動の前に呼ぶ）。
require_node_version() {
    local node_path node_version major
    if ! node_path="$(command -v node)"; then
        err "node が見つかりません。Node.js ${REQUIRED_NODE_MAJOR}以降をインストールし、PATHを通してください。"
        return 1
    fi
    node_version="$("${node_path}" -v 2>/dev/null || true)"
    major="${node_version#v}"
    major="${major%%.*}"
    if ! [[ "${major}" =~ ^[0-9]+$ ]] || [ "${major}" -lt "${REQUIRED_NODE_MAJOR}" ]; then
        err "Node.js ${REQUIRED_NODE_MAJOR}以降が必要ですが、PATH上のnodeは ${node_version:-バージョン不明}（${node_path}）です。"
        err "nodenv/nvm等で${REQUIRED_NODE_MAJOR}以降を有効にするか、古いnodeより前にNode.js ${REQUIRED_NODE_MAJOR}以降のディレクトリがPATHに来るようにしてから再実行してください。"
        return 1
    fi
}
