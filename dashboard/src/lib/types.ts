import {
  STATUS_IN_PROGRESS,
  STATUS_IN_REVIEW,
  STATUS_NEEDS_HUMAN_DECISION,
  STATUS_TODO,
  type StatusLabel,
} from "./status";

/** `gh issue list --json comments` の1要素。 */
export interface IssueComment {
  body: string;
  createdAt: string;
  author?: { login: string };
  url: string;
}

/** GET /api/state の decisions/reviews 配列要素。オーケストレータのIssueSummaryに対応。 */
export interface IssueSummary {
  repo: string;
  number: number;
  title: string;
  labels: string[];
  comments: IssueComment[];
  updated_at: string;
  /**
   * `status:in-review` のissueについてのみ、対応PRを一意に特定できた場合のPR番号が入る
   * （issue #58）。候補が0件または2件以上の場合はnull（issue #206）。
   */
  pr_number: number | null;
  /** `status:in-review` のissueの対応PR候補（issue #206）。 */
  pr_candidates: PrCandidate[];
  /**
   * 利用リミット待ちで自動再開が予定されている判断待ちissueのみ（issue #331）。
   * 最新コメントの利用リミット待ちマーカーからオーケストレータが埋める。
   */
  limit_wait?: LimitWaitInfo | null;
}

/** 利用リミット待ちの情報（issue #331）。オーケストレータのLimitWaitInfoに対応する。 */
export interface LimitWaitInfo {
  /** 解除予定時刻（ISO 8601、タイムゾーン付き）。過ぎた後のポーリングで自動再開する。 */
  reset_at: string;
  /** 連続の自動再開のうち何回目の待機か（1始まり）。 */
  attempt: number;
}

/** issueの対応PR候補。オーケストレータのPrCandidateに対応する（issue #206）。 */
export interface PrCandidate {
  number: number;
  title: string;
  url: string;
  is_draft: boolean;
  head_ref_name: string;
  base_ref_name: string;
}

/**
 * GET /api/state の status_counts。オーケストレータのstatus_counts（`aggregate()`、
 * issue #115）に対応する、状態別のOPEN issue件数。`untagged`は5つの状態ラベルの
 * いずれも付与されていないissue（ラベル付け漏れの検知用途）で、`StatusLabel`の
 * 値域には含まれない。`status:closed`は含まない。
 */
export interface StatusCounts {
  [STATUS_TODO]: number;
  [STATUS_IN_PROGRESS]: number;
  [STATUS_NEEDS_HUMAN_DECISION]: number;
  [STATUS_IN_REVIEW]: number;
  untagged: number;
}

/**
 * ディスパッチキュー上の1エントリ（issue #233）。issueが一覧に無ければtitle・labelともnull。
 * AI計画ジョブ（issue #335）は`kind: "plan"`で、`number`は負の内部番号（表示に使わない）、
 * `title`は依頼文の1行目（解決できなければnull）、`label`は常にnull。
 * 旧オーケストレータは`kind`等を返さないため省略可能とし、省略時は自走タスクとして扱う。
 */
export interface QueueEntry {
  number: number;
  title: string | null;
  label: StatusLabel | null;
  kind?: "issue" | "plan";
  plan_job_id?: string | null;
  inbox_issue_number?: number | null;
  /** 計画ジョブが既に計画を持つ（修正指示の実行・待機中）か。 */
  plan_revising?: boolean;
}

/** プロジェクトのディスパッチキュー状態（実行中1件＋待機中、待機はFIFO順）。 */
export interface ProjectQueue {
  running: QueueEntry | null;
  waiting: QueueEntry[];
}

/**
 * GET /api/state の project_status 配列要素。オーケストレータのProjectStatus
 * （`aggregate()`）に対応する、プロジェクト（リポジトリ）単位の「並行状況」ウィジェット
 * 向け集計。かつての横断タイムライン（`activity`）はissue #121で廃止され、この
 * フィールドに一本化された。
 */
/** 「作業中」のうちキューに載っていない分の理由別件数（issue #272）。 */
export interface InProgressBreakdown {
  /** CI完了待ち（Agent Runnerが意図的に待機中の正常な状態）。 */
  ci_waiting: number;
  /** ラベルだけin-progressで実行プロセスが無い孤立状態（issue #50）。 */
  orphaned: number;
}

export interface ProjectStatusSummary {
  repo: string;
  /** 直近更新issueの状態ラベル。管理対象issueが1件も無いリポジトリはnull。 */
  label: StatusLabel | null;
  number: number | null;
  title: string | null;
  /** `status:in-progress`なのに対応するAgent Runnerが実行中でない孤立状態か（issue #50）。 */
  is_orphaned: boolean;
  /** そのリポジトリ単体の状態別OPEN issue件数（`status:closed`は含まない）。 */
  counts: StatusCounts;
  /** オーケストレータが実際にGitHubからこのリポジトリを取得した時刻（ISO 8601、issue #197）。 */
  fetched_at: string | null;
  /** リクエスト時点のディスパッチキュー状態（issue #233）。 */
  queue: ProjectQueue;
  /** 「作業中」件数のうちキュー外の理由別内訳（リクエスト時点、issue #272）。 */
  in_progress_breakdown?: InProgressBreakdown;
}

export interface AggregatedState {
  decisions: IssueSummary[];
  reviews: IssueSummary[];
  project_status: ProjectStatusSummary[];
  status_counts: StatusCounts;
  /** オーケストレータの最終ポーリング時刻（ISO 8601、issue #197）。未ポーリングならnull。 */
  last_polled_at: string | null;
}

export const EMPTY_STATUS_COUNTS: StatusCounts = {
  [STATUS_TODO]: 0,
  [STATUS_IN_PROGRESS]: 0,
  [STATUS_NEEDS_HUMAN_DECISION]: 0,
  [STATUS_IN_REVIEW]: 0,
  untagged: 0,
};

export interface ProjectsResponse {
  repos: string[];
  settings: Record<string, ProjectExecutionSettings>;
}

// 自走タスク本体の実行手段（issue #148・#174・#176、basic-design.md 4章）。
export type ExecutionMode = "claude_code" | "litellm_proxy";

export interface ProjectExecutionSettings {
  execution_mode: ExecutionMode;
  litellm_model: string | null;
}

/** GET /api/projects/{owner}/{name}/settings のレスポンス。 */
export interface ProjectSettingsResponse extends ProjectExecutionSettings {
  repo: string;
  /** `config/litellm_config.yaml`の`model_list`のうち当該repo向けに定義済みのモデルエイリアス。 */
  available_models: string[];
}

/** PATCH /api/projects/{owner}/{name}/settings（オーケストレータへプロキシ）のレスポンス。 */
export interface UpdateProjectSettingsResult extends ProjectExecutionSettings {
  repo: string;
}

export type InstructAction = "approve" | "instruct";

export interface InstructResult {
  action: InstructAction;
  comment: string;
  label: string | null;
  dispatched: boolean;
}

/** GET .../issues/{n}/dispatch-status のレスポンス（issue #215）。 */
export type DispatchState =
  | "running"
  | "queued"
  | "completed"
  | "not_dispatched"
  | "orphaned_in_progress"
  | "not_managed";

export interface DispatchStatus {
  state: DispatchState;
  label: string | null;
  redispatchable: boolean;
  pending_message: string | null;
  pending_comment_id: string | null;
  pending_comment_author: string | null;
  pending_comment_created_at: string | null;
  pending_comment_url: string | null;
  detail: string;
}

export type Dispatch = "immediate" | "queued";

export interface CreateIssueResult {
  issue_number: number;
  dispatched: boolean;
}

// instruct/create_issueの処理中にサーバ側（orchestrator/orchestrator/instruct.py の
// on_stageコールバック）が実際に完了したステップを返す（"comment"/"label"/"issue"/
// "dispatch"）。処理が見つからない・未開始の場合はnull。
export interface ProgressResponse {
  stage: string | null;
}

/** GET /api/usage の daily 配列要素。オーケストレータのDailyModelUsageに対応。 */
export interface DailyUsage {
  date: string;
  model: string;
  input_tokens: number;
  output_tokens: number;
  total_cost_usd: number;
}

/** GET /api/usage の currentLimit。オーケストレータのLimitStatusに対応。 */
export interface CurrentLimitStatus {
  repo: string;
  issue_number: number;
  recorded_at: string;
  api_error_status: number | null;
  error_message: string;
  reset_at_text: string | null;
}

export interface UsageResponse {
  daily: DailyUsage[];
  currentLimit: CurrentLimitStatus | null;
}

/** GET /api/projects/{owner}/{name}/issues の issues 配列要素（issue #116）。 */
export interface ProjectIssue {
  number: number;
  title: string;
  /** 表示に採用する状態ラベル。タグなし（OPENで状態ラベル無し）はnull。 */
  label: StatusLabel | null;
  state: string;
  comments_count: number;
  updated_at: string;
  /** `status:in-progress`なのに対応するAgent Runnerが実行中でない孤立状態か（issue #50）。 */
  is_orphaned: boolean;
  /** マイルストーンのタイトル（issue #303）。未設定はnull。古いキャッシュでは欠ける。 */
  milestone?: string | null;
  /** 状態ラベル以外のラベル名（issue #303）。古いキャッシュでは欠ける。 */
  tags?: string[];
}

/** GET /api/projects/{repo}/issues/{n} の応答（issue #231）。返信UIの引用表示用。 */
export interface IssueDetail {
  repo: string;
  number: number;
  body: string;
  author: { login: string } | null;
  created_at: string | null;
  url: string | null;
  comments: IssueComment[];
}

/** inbox項目の種別（issue #288）。GitHubラベル `bug` / `enhancement` / `other` に対応。 */
export type InboxKind = "bug" | "enhancement" | "other";

/** inbox項目（`inbox`ラベル付きissue、issue #288）。 */
export interface InboxItem {
  number: number;
  title: string;
  kind: InboxKind;
  body: string;
  /** 登録日時（ISO 8601）。 */
  created_at: string;
}

export interface ProjectIssuesResponse {
  repo: string;
  issues: ProjectIssue[];
  /** OPENなinbox項目（登録日時の新しい順、issue #288）。 */
  inbox?: InboxItem[];
  /**
   * オープン中のマイルストーンのタイトル一覧（issue #308）。マイルストーンフィルタの
   * 選択肢をこれに絞る。取得失敗時は`null`（絞り込まず全マイルストーンを選択肢にする）。
   */
  open_milestones?: string[] | null;
  /**
   * 変更UIの選択肢となるラベル名一覧（状態ラベルを除く、issue #305）。取得失敗時は`null`
   * （マイルストーン・ラベルの変更UIを無効にする）。
   */
  labels?: string[] | null;
}

/**
 * 状態タブのキー（issue #352）。状態ラベル5種、`untagged`（Openで状態ラベル未付与）、
 * `open`（「すべて」で完了を表示しない）、`all`（「すべて」で完了も表示）。
 */
export type IssueStatusFilter = StatusLabel | "untagged" | "open" | "all";

/** 状態タブごとの全件数（issue #352）。 */
export type IssueCounts = Partial<Record<IssueStatusFilter, number>>;

/** GET /api/projects/{owner}/{name}/issues の応答（状態タブ1つ分の1ページ、issue #352）。 */
export interface ProjectIssuesPage {
  repo: string;
  status: IssueStatusFilter;
  sort: "desc" | "asc";
  /** サーバー側で並べ替え済み。最大50件。 */
  issues: ProjectIssue[];
  /** 続きを取得するカーソル。続きが無ければ`null`。 */
  next_cursor: string | null;
  has_more: boolean;
  counts: IssueCounts;
  /** 以下は初回（カーソルなし）のみ。 */
  inbox?: InboxItem[];
  open_milestones?: string[] | null;
  labels?: string[] | null;
}

/** マイルストーンの変更指定（issue #305）。 */
export type MilestoneChange =
  { mode: "keep" } | { mode: "clear" } | { mode: "set"; value: string };

/** PATCH /api/projects/{owner}/{name}/issues/meta のリクエスト（issue #305）。 */
export interface IssuesMetaInput {
  issues: number[];
  milestone: MilestoneChange;
  add_labels: string[];
  remove_labels: string[];
}

/** 一括変更の結果。部分失敗は`failed`に載る（issue #305）。 */
export interface IssuesMetaResult {
  succeeded: number[];
  failed: { number: number; error: string }[];
}

/** GET /api/snippets の snippets 配列要素（返信欄の定型文、issue #323）。 */
export interface Snippet {
  id: string;
  title: string;
  body: string;
}

/** GET /api/prompts の prompts 配列要素（issue #149）。 */
export interface PromptInfo {
  key: string;
  title: string;
  description: string;
  /** 現在の本文（上書きがあれば上書き、無ければデフォルト）。 */
  text: string;
  default: string;
  is_default: boolean;
  required_tokens: { token: string; reason: string }[];
  /** 本文中で使えるプレースホルダ名（波括弧なし）。 */
  placeholders: string[];
  /** falseの項目（ユーザーの呼称等）は改行・波括弧を含められない短い語句。 */
  multiline: boolean;
}
