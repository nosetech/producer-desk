import { HttpError } from "./api";
import { buildMetaInput, type MetaDraft } from "./issueMeta";
import { JobFailure } from "./jobs";
import type { IssuesMetaInput, IssuesMetaResult } from "./types";
import type { JobSpec } from "./useJobs";

/** 更新に失敗した行のエラー（リポジトリ → issue番号 → 理由）。 */
export type IssueFails = Readonly<
  Record<string, Readonly<Record<number, string>>>
>;

/**
 * `numbers`の古いエラーを消し、`failed`を書き込む。プロジェクトを切り替えても失敗の印が
 * 残るよう、アプリ全体の状態として持つ（issue #364）。
 */
export function mergeIssueFails(
  prev: Readonly<Record<number, string>>,
  numbers: readonly number[],
  failed: IssuesMetaResult["failed"],
): Record<number, string> {
  const next: Record<number, string> = { ...prev };
  for (const n of numbers) delete next[n];
  for (const f of failed) next[f.number] = f.error;
  return next;
}

const READ_ONLY_REASON = "読み取り専用モードのため変更できませんでした";

/**
 * 行の失敗印の文言。再試行の案内は、ヘッダーの処理状況にジョブが残っている間だけ付ける
 * （破棄した後は再試行できないため）。
 */
export function failMarkText(reason: string, retryable: boolean): string {
  return retryable
    ? `${reason.replace(/。$/, "")}。ヘッダーの処理状況から再試行してください。`
    : reason;
}

/** `keep`がtrueのissueの失敗印だけを残す。 */
export function filterIssueFails(
  prev: Readonly<Record<number, string>>,
  keep: (issueNumber: number) => boolean,
): Record<number, string> {
  return Object.fromEntries(
    Object.entries(prev).filter(([n]) => keep(Number(n))),
  );
}

interface MetaJobParams {
  repo: string;
  numbers: readonly number[];
  draft: MetaDraft;
  patch: (repo: string, input: IssuesMetaInput) => Promise<IssuesMetaResult>;
  updateFails: (
    repo: string,
    update: (prev: Readonly<Record<number, string>>) => Record<number, string>,
  ) => void;
}

/**
 * マイルストーン・ラベル変更のバックグラウンドジョブ（issue #364）。一部でも失敗したら
 * （通信エラー・403を含む）失敗した行に印を付けて`JobFailure`を投げる。ジョブは失敗分だけを
 * 対象に残り、ヘッダーの処理状況から失敗分の再試行・破棄ができる。
 */
export function buildMetaJobSpec(params: MetaJobParams): JobSpec {
  return metaSpec(params, params.numbers.length > 1);
}

/** `bulk`は一括操作かどうか。再試行で対象が1件になっても一括の表示のままにする。 */
function metaSpec(params: MetaJobParams, bulk: boolean): JobSpec {
  const { repo, draft, patch, updateFails } = params;
  const input = buildMetaInput(new Set(params.numbers), draft);
  const targets = input.issues;
  const repoName = repo.split("/")[1] ?? repo;

  const fail = (
    failed: IssuesMetaResult["failed"],
    reason: string,
    {
      readOnly = false,
      unknownOutcome = false,
    }: { readOnly?: boolean; unknownOutcome?: boolean } = {},
  ) => {
    updateFails(repo, (prev) => mergeIssueFails(prev, targets, failed));
    const succeeded = targets.length - failed.length;
    const what = bulk ? `${failed.length}件の` : `#${targets[0]} `;
    const failedNumbers = failed.map((f) => f.number);
    return new JobFailure(reason, {
      failedNumbers,
      toast:
        succeeded > 0
          ? `${repoName}: ${succeeded}件成功・${failed.length}件失敗`
          : `${repoName}: ${readOnly ? "読み取り専用モードのため、" : ""}${what}マイルストーン・ラベルを変更できませんでした`,
      changed: succeeded > 0 || unknownOutcome,
      retry: metaSpec({ ...params, numbers: failedNumbers }, bulk),
    });
  };

  return {
    kind: "meta",
    repo,
    ...(bulk ? { numbers: targets } : { number: targets[0] }),
    title: `マイルストーン・ラベルの変更（${targets.map((n) => `#${n}`).join(", ")}）`,
    stages: [
      { key: "apply", label: "マイルストーン・ラベルを変更中", note: "GitHub" },
    ],
    exec: async () => {
      updateFails(repo, (prev) => mergeIssueFails(prev, targets, []));
      let result: IssuesMetaResult;
      try {
        result = await patch(repo, input);
      } catch (e) {
        const readOnly = e instanceof HttpError && e.status === 403;
        const reason = readOnly
          ? READ_ONLY_REASON
          : e instanceof Error
            ? e.message
            : "不明なエラー";
        // 403以外（タイムアウト等）はGitHub側に一部反映された可能性があるため再取得する。
        throw fail(
          targets.map((number) => ({ number, error: reason })),
          reason,
          { readOnly, unknownOutcome: !readOnly },
        );
      }
      if (result.failed.length > 0) {
        throw fail(result.failed, result.failed[0].error);
      }
      return result;
    },
    successMessage: bulk
      ? `${repoName}: ${targets.length}件を更新しました`
      : `${repoName}: #${targets[0]} を更新しました`,
  };
}
