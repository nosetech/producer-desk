import type { AttachmentPayload } from "./mediaAttach";
import {
  EMPTY_STATUS_COUNTS,
  type AggregatedState,
  type CreateIssueResult,
  type DispatchStatus,
  type Dispatch,
  type ExecutionMode,
  type InboxKind,
  type IssuesMetaInput,
  type IssuesMetaResult,
  type InstructAction,
  type InstructResult,
  type IssueDetail,
  type Snippet,
  type PrCandidate,
  type ProgressResponse,
  type IssueStatusFilter,
  type ProjectIssuesPage,
  type ProjectIssuesResponse,
  type ProjectSettingsResponse,
  type ProjectsResponse,
  type UpdateProjectSettingsResult,
  type UsageResponse,
} from "./types";
import {
  DEFAULT_DASHBOARD_SETTINGS,
  parseDashboardSettings,
  type DashboardSettings,
} from "./settings";

/**
 * 承認時に対応PRを一意に特定できなかった場合のエラー（409 `pr_selection_required`、
 * issue #206）。ポーリング後に候補が変わった場合等に、返された最新の候補で
 * PR選択UIを開くために使う。
 */
export class PrSelectionRequiredError extends Error {
  readonly candidates: PrCandidate[];

  constructor(message: string, candidates: PrCandidate[]) {
    super(message);
    this.name = "PrSelectionRequiredError";
    this.candidates = candidates;
  }
}

/** APIがエラー応答を返したときの例外。`status`でHTTPステータスを判別できる。 */
export class HttpError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "HttpError";
    this.status = status;
  }
}

async function parseJsonOrThrow<T>(res: Response): Promise<T> {
  const data = await res.json();
  if (!res.ok) {
    const message =
      typeof data?.error === "string" ? data.error : `HTTP ${res.status}`;
    if (res.status === 409 && data?.code === "pr_selection_required") {
      throw new PrSelectionRequiredError(
        message,
        Array.isArray(data.pr_candidates) ? data.pr_candidates : [],
      );
    }
    throw new HttpError(message, res.status);
  }
  return data as T;
}

/** 定型文一覧（issue #323）。 */
export function fetchSnippets(): Promise<{ snippets: Snippet[] }> {
  return fetch("/api/snippets", { cache: "no-store" }).then((res) =>
    parseJsonOrThrow<{ snippets: Snippet[] }>(res),
  );
}

/** 定型文の追加（`id`なし）・更新。 */
export function saveSnippet(
  input: { title: string; body: string },
  id?: string,
): Promise<Snippet> {
  return fetch(
    id ? `/api/snippets/${encodeURIComponent(id)}` : "/api/snippets",
    {
      method: id ? "PUT" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    },
  ).then((res) => parseJsonOrThrow<Snippet>(res));
}

export function deleteSnippet(id: string): Promise<{ snippets: Snippet[] }> {
  return fetch(`/api/snippets/${encodeURIComponent(id)}`, {
    method: "DELETE",
  }).then((res) => parseJsonOrThrow<{ snippets: Snippet[] }>(res));
}

export function reorderSnippets(
  ids: string[],
): Promise<{ snippets: Snippet[] }> {
  return fetch("/api/snippets/order", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ids }),
  }).then((res) => parseJsonOrThrow<{ snippets: Snippet[] }>(res));
}

export function fetchState(): Promise<AggregatedState> {
  return fetch("/api/state", { cache: "no-store" })
    .then((res) => parseJsonOrThrow<AggregatedState>(res))
    .then((data) => ({
      // orchestrator・dashboardは別プロセスとして個別に再起動されるため、
      // dashboardの再起動後もorchestratorがまだ旧コードのままの期間は
      // レスポンスに新フィールドが含まれないことがある（issue #58デプロイ後に発生）。
      // 欠けているフィールドは空配列にフォールバックし、両プロセスの
      // 再起動タイミングがずれても画面がクラッシュしないようにする。
      decisions: data.decisions ?? [],
      reviews: (data.reviews ?? []).map((r) => ({
        ...r,
        pr_candidates: r.pr_candidates ?? [],
      })),
      project_status: (data.project_status ?? []).map((p) => ({
        ...p,
        fetched_at: p.fetched_at ?? null,
      })),
      status_counts: data.status_counts ?? EMPTY_STATUS_COUNTS,
      last_polled_at: data.last_polled_at ?? null,
    }));
}

export function fetchProjects(): Promise<ProjectsResponse> {
  return fetch("/api/projects", { cache: "no-store" })
    .then((res) => parseJsonOrThrow<ProjectsResponse>(res))
    .then((data) => ({
      repos: data.repos ?? [],
      settings: data.settings ?? {},
    }));
}

export function fetchUsage(): Promise<UsageResponse> {
  return fetch("/api/usage", { cache: "no-store" }).then((res) =>
    parseJsonOrThrow<UsageResponse>(res),
  );
}

/** 取得失敗・不正値は従来の固定値にフォールバックする（issue #201）。 */
export function fetchSettings(): Promise<DashboardSettings> {
  return fetch("/api/settings", { cache: "no-store" })
    .then((res) => parseJsonOrThrow<unknown>(res))
    .then(parseDashboardSettings)
    .catch(() => DEFAULT_DASHBOARD_SETTINGS);
}

function repoPath(repo: string): string {
  const [owner, name] = repo.split("/");
  return `/api/projects/${owner}/${name}`;
}

export function postInstruct(
  repo: string,
  issueNumber: number,
  action: InstructAction,
  message?: string,
  progressId?: string,
  prNumber?: number,
  /** 画像・動画の添付（issue #301）。 */
  attachments?: AttachmentPayload[],
): Promise<InstructResult> {
  return fetch(`${repoPath(repo)}/issues/${issueNumber}/instruct`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      action,
      message,
      progressId,
      prNumber,
      ...(attachments?.length ? { attachments } : {}),
    }),
  }).then((res) => parseJsonOrThrow<InstructResult>(res));
}

/** 指示の処理状態を診断する（issue #215）。 */
export function fetchDispatchStatus(
  repo: string,
  issueNumber: number,
): Promise<DispatchStatus> {
  return fetch(`${repoPath(repo)}/issues/${issueNumber}/dispatch-status`, {
    cache: "no-store",
  }).then((res) => parseJsonOrThrow<DispatchStatus>(res));
}

/** 未処理の指示をコメント再投稿なしで再実行する（issue #215）。 */
export function postRedispatch(
  repo: string,
  issueNumber: number,
  progressId?: string,
): Promise<{ dispatched: boolean; comment: string | null }> {
  return fetch(`${repoPath(repo)}/issues/${issueNumber}/redispatch`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ progressId }),
  }).then((res) =>
    parseJsonOrThrow<{ dispatched: boolean; comment: string | null }>(res),
  );
}

/**
 * 判断待ちのissueをレビュー待ち（status:in-review）へ変更する（issue #274）。
 * ラベル変更のみで、AIへの指示コメントは投稿されない。
 */
export function postMarkInReview(
  repo: string,
  issueNumber: number,
  progressId?: string,
): Promise<{ label: string }> {
  return fetch(`${repoPath(repo)}/issues/${issueNumber}/mark-in-review`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ progressId }),
  }).then((res) => parseJsonOrThrow<{ label: string }>(res));
}

/**
 * タグなし（状態ラベル未付与）のissueに`status:todo`を付与する（issue #357）。
 * ラベル変更のみで、AIへの指示コメントの投稿・ディスパッチは行われない。
 */
export function postMarkTodo(
  repo: string,
  issueNumber: number,
  progressId?: string,
): Promise<{ label: string }> {
  return fetch(`${repoPath(repo)}/issues/${issueNumber}/mark-todo`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ progressId }),
  }).then((res) => parseJsonOrThrow<{ label: string }>(res));
}

/**
 * 利用リミット待ちの自動再開を取り消す（issue #331）。取り消しコメントを投稿するだけで、
 * ラベルは変えない（判断待ちのまま）。
 */
export function postCancelLimitWait(
  repo: string,
  issueNumber: number,
  progressId?: string,
): Promise<{ cancelled: boolean }> {
  return fetch(`${repoPath(repo)}/issues/${issueNumber}/limit-wait/cancel`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ progressId }),
  }).then((res) => parseJsonOrThrow<{ cancelled: boolean }>(res));
}

export type PlanJobStatus = "queued" | "running" | "succeeded" | "failed";
/** 失敗種別。`interrupted`はオーケストレータ再起動で中断されたジョブ。 */
export type PlanJobErrorCode =
  "parse" | "timeout" | "limit" | "failed" | "interrupted";

/** AI計画ジョブ（issue #299）。オーケストレータが保持し、承認・破棄まで残る。 */
export interface PlanJob {
  id: string;
  repo: string;
  request: string;
  model: string | null;
  inboxIssueNumber: number | null;
  status: PlanJobStatus;
  /** 修正中は直前の結果を残す。 */
  result: { title: string; body: string } | null;
  error: { code: PlanJobErrorCode; message: string } | null;
  history: { instruction: string; at: string }[];
  /** 実行中の修正指示（初回生成ならnull）。 */
  pendingInstruction: string | null;
  version: number;
  /** キュー待ちの順位（1始まり）。待機中でなければnull。 */
  queuePosition: number | null;
  createdAt: string;
  updatedAt: string;
}

/** 計画ジョブの一覧を取得する（inboxIssueNumberでinbox項目と突き合わせる）。 */
export function fetchPlanJobs(repo: string): Promise<{ jobs: PlanJob[] }> {
  return fetch(`${repoPath(repo)}/issue-plans`, { cache: "no-store" }).then(
    (res) => parseJsonOrThrow<{ jobs: PlanJob[] }>(res),
  );
}

/**
 * やりたいことからissueの計画（タイトル・本文）の作成を依頼する（issue #299）。
 * ジョブを投入して即時返る（完了は待たない）。結果はジョブ一覧のポーリングで受け取る。
 * issueは作成しない。承認後の登録は`postCreateIssue`を使う。
 */
export function postIssuePlan(
  repo: string,
  input: {
    request: string;
    /** モデル選択値（`claude_code` / `litellm:<alias>`）。省略時はプロジェクトの既定。 */
    model?: string;
    /** inbox項目由来の計画のとき、その項目のissue番号。 */
    inboxIssueNumber?: number;
  },
): Promise<{ id: string; status: PlanJobStatus }> {
  return fetch(`${repoPath(repo)}/issue-plans`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  }).then((res) =>
    parseJsonOrThrow<{ id: string; status: PlanJobStatus }>(res),
  );
}

const planPath = (repo: string, id: string) =>
  `${repoPath(repo)}/issue-plans/${encodeURIComponent(id)}`;

/** 修正指示を投入する（バックグラウンドで再生成。直前の計画は残る）。 */
export function postReviseIssuePlan(
  repo: string,
  id: string,
  instruction: string,
  model?: string,
): Promise<{ id: string; status: PlanJobStatus }> {
  return fetch(`${planPath(repo, id)}/revise`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ instruction, ...(model ? { model } : {}) }),
  }).then((res) =>
    parseJsonOrThrow<{ id: string; status: PlanJobStatus }>(res),
  );
}

/** 失敗した計画を再試行する。 */
export function postRetryIssuePlan(
  repo: string,
  id: string,
): Promise<{ id: string; status: PlanJobStatus }> {
  return fetch(`${planPath(repo, id)}/retry`, { method: "POST" }).then((res) =>
    parseJsonOrThrow<{ id: string; status: PlanJobStatus }>(res),
  );
}

/** 確認画面での直接編集（タイトル・本文）を保存する。 */
export function patchIssuePlan(
  repo: string,
  id: string,
  input: { title: string; body: string },
): Promise<PlanJob> {
  return fetch(planPath(repo, id), {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  }).then((res) => parseJsonOrThrow<PlanJob>(res));
}

/** 計画を破棄する。承認（issue登録）成功後の後始末にも使う。 */
export function deleteIssuePlan(repo: string, id: string): Promise<unknown> {
  return fetch(planPath(repo, id), { method: "DELETE" }).then((res) =>
    parseJsonOrThrow<unknown>(res),
  );
}

/**
 * issueを作成して登録する。`issueNumber`を渡すと新規作成せず、そのinbox項目を
 * 通常のissue（`status:todo`）へ昇格する（issue #288）。
 */
export function postCreateIssue(
  repo: string,
  title: string,
  prompt: string,
  dispatch: Dispatch,
  progressId?: string,
  issueNumber?: number,
  /** 画像・動画の添付（issue #301）。 */
  attachments?: AttachmentPayload[],
): Promise<CreateIssueResult> {
  return fetch(`${repoPath(repo)}/issues`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      title,
      prompt,
      dispatch,
      progressId,
      issueNumber,
      ...(attachments?.length ? { attachments } : {}),
    }),
  }).then((res) => parseJsonOrThrow<CreateIssueResult>(res));
}

export interface InboxInput {
  kind: InboxKind;
  title: string;
  body: string;
}

/** inbox項目を登録する（issue #288）。ディスパッチはされない。 */
export function postInbox(
  repo: string,
  input: InboxInput,
): Promise<{ issue_number: number }> {
  return fetch(`${repoPath(repo)}/inbox`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  }).then((res) => parseJsonOrThrow<{ issue_number: number }>(res));
}

/** inbox項目のタイトル・本文・種別を編集する（issue #288）。 */
export function patchInbox(
  repo: string,
  issueNumber: number,
  input: InboxInput,
): Promise<{ issue_number: number }> {
  return fetch(`${repoPath(repo)}/inbox/${issueNumber}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  }).then((res) => parseJsonOrThrow<{ issue_number: number }>(res));
}

/** inbox項目を削除（not plannedでクローズ）する（issue #288）。 */
export function deleteInbox(
  repo: string,
  issueNumber: number,
): Promise<{ issue_number: number }> {
  return fetch(`${repoPath(repo)}/inbox/${issueNumber}`, {
    method: "DELETE",
  }).then((res) => parseJsonOrThrow<{ issue_number: number }>(res));
}

export function fetchProjectSettings(
  repo: string,
): Promise<ProjectSettingsResponse> {
  return fetch(`${repoPath(repo)}/settings`, { cache: "no-store" }).then(
    (res) => parseJsonOrThrow<ProjectSettingsResponse>(res),
  );
}

export function patchProjectSettings(
  repo: string,
  executionMode: ExecutionMode,
  litellmModel: string | null,
): Promise<UpdateProjectSettingsResult> {
  return fetch(`${repoPath(repo)}/settings`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      execution_mode: executionMode,
      litellm_model: litellmModel,
    }),
  }).then((res) => parseJsonOrThrow<UpdateProjectSettingsResult>(res));
}

// 指示送信中の実際の進捗（orchestrator/orchestrator/server.py の ProgressStore）を
// 取得する。ComposerBarが送信中に短間隔でポーリングし、擬似進行ではなく実際に
// 完了したステップを表示するために使う。
export function fetchProgress(progressId: string): Promise<ProgressResponse> {
  return fetch(`/api/progress/${progressId}`, { cache: "no-store" }).then(
    (res) => parseJsonOrThrow<ProgressResponse>(res),
  );
}

/** 単一issueの本文とコメントを取得する（issue #231）。 */
export function fetchIssueDetail(
  repo: string,
  issueNumber: number,
): Promise<IssueDetail> {
  return fetch(`${repoPath(repo)}/issues/${issueNumber}`, {
    cache: "no-store",
  }).then((res) => parseJsonOrThrow<IssueDetail>(res));
}

/** issueのマイルストーン・ラベルを一括変更する（issue #305）。 */
export function patchIssuesMeta(
  repo: string,
  input: IssuesMetaInput,
): Promise<IssuesMetaResult> {
  return fetch(`${repoPath(repo)}/issues/meta`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  }).then((res) => parseJsonOrThrow<IssuesMetaResult>(res));
}

/**
 * 状態タブ1つ分のissueを最大50件取得する（issue #352）。`cursor`に前ページの
 * `next_cursor`を渡すと続きを取得する。
 */
export function fetchProjectIssuesPage(
  repo: string,
  status: IssueStatusFilter,
  sort: "desc" | "asc",
  cursor: string | null = null,
): Promise<ProjectIssuesPage> {
  // inbox・マイルストーン・ラベルはプロジェクト単位の再取得（postRefreshProject）で得るため、
  // 初回ページでも省略させて取得を速くする（`meta=0`）。
  const params = new URLSearchParams({ status, sort, meta: "0" });
  if (cursor) params.set("cursor", cursor);
  return fetch(`${repoPath(repo)}/issues?${params}`, {
    cache: "no-store",
  }).then((res) => parseJsonOrThrow<ProjectIssuesPage>(res));
}

/**
 * 1プロジェクト分のissue・ラベル情報をGitHubから再取得する（issue #197）。
 * オーケストレータのStateStoreも当該リポジトリ分のみ更新されるため、呼び出し後に
 * `useApp().refresh()` でラベル別件数・更新時刻を反映する。
 */
export function postRefreshProject(
  repo: string,
): Promise<ProjectIssuesResponse> {
  return fetch(`${repoPath(repo)}/refresh`, {
    method: "POST",
    cache: "no-store",
  }).then((res) => parseJsonOrThrow<ProjectIssuesResponse>(res));
}

/** 全プロジェクトの情報をGitHubから再取得する（issue #197）。 */
export function postRefreshAll(): Promise<void> {
  return fetch("/api/refresh", { method: "POST", cache: "no-store" }).then(
    (res) => parseJsonOrThrow<unknown>(res).then(() => undefined),
  );
}
