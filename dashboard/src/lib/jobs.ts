import type { StageDef } from "./stageProgress";
import type { JobSpec } from "./useJobs";

export type JobKind =
  | "approve"
  | "merge"
  | "reply"
  | "new"
  | "rerun"
  | "relabel"
  | "limitResume"
  | "limitCancel"
  /** マイルストーン・ラベルの変更（issue #364）。 */
  | "meta";

/**
 * 画面操作（承認・マージ・返信・新規作成）のバックグラウンド実行状態（issue #212）。
 * issue単位（`repo#number`）で保持し、別プロジェクト・別issueの操作を互いに妨げない。
 * 新規作成はissue番号が未確定のため、操作ごとに一意なキーを持つ。複数issueへの一括変更
 * （issue #364）も一意なキーを持ち、対象を`numbers`に持つ。
 */
export interface Job {
  key: string;
  kind: JobKind;
  repo: string;
  /** 新規作成ではundefined（作成前はissue番号が無い）。一括操作でもundefined。 */
  number?: number;
  /** 一括操作の対象issue番号（issue #364）。 */
  numbers?: number[];
  /** 一部失敗で残っているジョブの失敗分（issue #364）。成功分は他の操作を妨げない。 */
  failedNumbers?: number[];
  title: string;
  stages: StageDef[];
  status: "running" | "error";
  errorMessage?: string;
  /** サーバのon_stageで通知された最新の完了段階（ポーリングで更新）。 */
  polledStage: string | null;
  progressId: string;
  /** 実行中の見出しの上書き（例: 「LiteLLM · qwen3-coder で再開中」。issue #331）。 */
  runningHeading?: string;
}

export function issueKey(repo: string, number: number): string {
  return `${repo}#${number}`;
}

/**
 * `exec`がこれを投げると、ジョブは失敗分だけを対象に失敗状態で残る（issue #364）。
 * 再試行は`retry`を実行する。
 */
export class JobFailure extends Error {
  readonly failedNumbers: number[];
  /** 失敗の通知文。 */
  readonly toast: string;
  /** 一部は反映されたため、一覧の再取得が必要か。 */
  readonly changed: boolean;
  readonly retry: JobSpec;

  constructor(
    message: string,
    detail: Pick<JobFailure, "failedNumbers" | "toast" | "changed" | "retry">,
  ) {
    super(message);
    this.failedNumbers = detail.failedNumbers;
    this.toast = detail.toast;
    this.changed = detail.changed;
    this.retry = detail.retry;
  }
}

/** ジョブが対象にしているissue番号。新規作成は空。 */
export function jobIssueNumbers(
  job: Pick<Job, "number" | "numbers" | "failedNumbers">,
): number[] {
  if (job.failedNumbers) return job.failedNumbers;
  return job.number !== undefined ? [job.number] : (job.numbers ?? []);
}

/** `numbers`のうち、実行中・失敗中のジョブ（一括操作を含む）が対象にしているもの。 */
export function busyIssueNumbers(
  jobs: Job[],
  repo: string,
  numbers: readonly number[],
): number[] {
  const busy = new Set(
    jobs.filter((j) => j.repo === repo).flatMap(jobIssueNumbers),
  );
  return numbers.filter((n) => busy.has(n));
}

/** 同一issueに対する実行中・失敗中の操作があれば二重操作として拒否する。 */
export function canStartJob(
  jobs: Job[],
  repo: string,
  number: number | undefined,
  numbers?: number[],
): boolean {
  return (
    busyIssueNumbers(jobs, repo, jobIssueNumbers({ number, numbers }))
      .length === 0
  );
}

export function findIssueJob(
  jobs: Job[],
  repo: string,
  number: number,
): Job | undefined {
  return jobs.find(
    (j) => j.repo === repo && jobIssueNumbers(j).includes(number),
  );
}

export function updateJob(
  jobs: Job[],
  key: string,
  patch: Partial<Job>,
): Job[] {
  return jobs.map((j) => (j.key === key ? { ...j, ...patch } : j));
}

export function removeJob(jobs: Job[], key: string): Job[] {
  return jobs.filter((j) => j.key !== key);
}

const FAIL_NOUN: Record<JobKind, string> = {
  approve: "承認",
  merge: "マージ",
  reply: "返信の送信",
  new: "issueの作成",
  rerun: "指示の再実行",
  relabel: "レビュー待ちへの変更",
  limitResume: "別モデルでの再開",
  limitCancel: "自動再開の取り消し",
  meta: "マイルストーン・ラベルの変更",
};

type JobTarget = Pick<Job, "repo" | "number" | "numbers" | "kind">;

export function jobLabel(job: JobTarget): string {
  const repoName = job.repo.split("/")[1] ?? job.repo;
  if (job.number !== undefined) return `${repoName} #${job.number}`;
  return job.numbers
    ? `${repoName}（${job.numbers.length}件）`
    : `${repoName}（新規）`;
}

/** 失敗したissueを特定できる通知文言（例: 「producer-desk #212 の承認に失敗しました。」）。 */
export function failureMessage(job: JobTarget) {
  return `${jobLabel(job)} の${FAIL_NOUN[job.kind]}に失敗しました。`;
}

/** 進行段階（完了済み段階の次）/ 全段階数の表示用。 */
export function progressCount(job: Job, polledIndex: number): string {
  const total = job.stages.length;
  const step = polledIndex + 1 + (job.status === "error" ? 0 : 1);
  return `${Math.min(step, total)} / ${total}`;
}

export function stageIndex(job: Job): number {
  const base = job.polledStage?.replace(/_skipped$/, "") ?? null;
  return base ? job.stages.findIndex((s) => s.key === base) : -1;
}
