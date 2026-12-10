import { describe, expect, it, vi } from "vitest";
import { HttpError } from "./api";
import { JobFailure } from "./jobs";
import {
  buildMetaJobSpec,
  failMarkText,
  filterIssueFails,
  mergeIssueFails,
  type IssueFails,
} from "./metaJob";
import type { IssuesMetaInput, IssuesMetaResult } from "./types";

const draft = {
  milestone: { mode: "keep" as const },
  addLabels: ["bug"],
  removeLabels: [],
};

type Patch = (
  repo: string,
  input: IssuesMetaInput,
) => Promise<IssuesMetaResult>;

function setup(
  numbers: number[],
  patch: Patch,
  initial: Record<number, string> = {},
) {
  let fails: IssueFails = { "o/app": initial };
  const patchMock = vi.fn(patch);
  const spec = buildMetaJobSpec({
    repo: "o/app",
    numbers,
    draft,
    patch: patchMock,
    updateFails: (repo, update) => {
      fails = { ...fails, [repo]: update(fails[repo] ?? {}) };
    },
  });
  return { spec, patchMock, fails: () => fails["o/app"] };
}

const succeedAll: Patch = async (_, input) => ({
  succeeded: input.issues,
  failed: [],
});

async function failureOf(run: Promise<unknown>): Promise<JobFailure> {
  const error = await run.then(
    () => null,
    (e: unknown) => e,
  );
  expect(error).toBeInstanceOf(JobFailure);
  return error as JobFailure;
}

describe("mergeIssueFails", () => {
  it("対象の古い印を消して新しい失敗を書き込み、対象外は残す", () => {
    expect(
      mergeIssueFails(
        { 1: "old", 2: "old", 9: "other" },
        [1, 2],
        [{ number: 2, error: "new" }],
      ),
    ).toEqual({ 2: "new", 9: "other" });
  });
});

describe("failMarkText", () => {
  it("再試行できる間だけ案内を付ける", () => {
    expect(failMarkText("offline。", true)).toBe(
      "offline。ヘッダーの処理状況から再試行してください。",
    );
    expect(failMarkText("offline。", false)).toBe("offline。");
  });
});

describe("filterIssueFails", () => {
  it("残す対象の印だけを返す", () => {
    expect(filterIssueFails({ 1: "a", 2: "b" }, (n) => n === 2)).toEqual({
      2: "b",
    });
  });
});

describe("buildMetaJobSpec", () => {
  it("1件ならissue単位、複数件なら対象一覧を持つジョブになる", () => {
    expect(setup([3], succeedAll).spec).toMatchObject({
      kind: "meta",
      number: 3,
    });
    const bulk = setup([5, 3], succeedAll).spec;
    expect(bulk.number).toBeUndefined();
    expect(bulk.numbers).toEqual([3, 5]);
    expect(bulk.title).toBe("マイルストーン・ラベルの変更（#3, #5）");
  });

  it("全件成功はプロジェクト名と件数（個別は番号）を通知する", async () => {
    const { spec, patchMock } = setup([1, 2], succeedAll);
    await spec.exec("p");
    expect(patchMock).toHaveBeenCalledWith("o/app", {
      issues: [1, 2],
      milestone: { mode: "keep" },
      add_labels: ["bug"],
      remove_labels: [],
    });
    expect(spec.successMessage).toBe("app: 2件を更新しました");
    expect(setup([7], succeedAll).spec.successMessage).toBe(
      "app: #7 を更新しました",
    );
  });

  it("部分失敗は失敗した行に印を残し、失敗分だけを再試行する", async () => {
    let calls = 0;
    const { spec, fails, patchMock } = setup([1, 2], async (_, input) =>
      calls++ === 0
        ? { succeeded: [1], failed: [{ number: 2, error: "boom" }] }
        : { succeeded: input.issues, failed: [] },
    );
    const failure = await failureOf(spec.exec("p"));
    expect(fails()).toEqual({ 2: "boom" });
    expect(failure.failedNumbers).toEqual([2]);
    expect(failure.toast).toBe("app: 1件成功・1件失敗");
    expect(failure.changed).toBe(true);
    // 一括の再試行は1件になっても一括の表示のまま。
    expect(failure.retry.numbers).toEqual([2]);
    await failure.retry.exec("p");
    expect(patchMock.mock.calls[1][1].issues).toEqual([2]);
    expect(fails()).toEqual({});
  });

  it("全件失敗はジョブの失敗にする", async () => {
    const { spec } = setup([1], async () => ({
      succeeded: [],
      failed: [{ number: 1, error: "boom" }],
    }));
    const failure = await failureOf(spec.exec("p"));
    expect(failure.message).toBe("boom");
    expect(failure.changed).toBe(false);
    expect(failure.toast).toBe(
      "app: #1 マイルストーン・ラベルを変更できませんでした",
    );
  });

  it("通信エラーは全対象を失敗にし、対象外の印は残す", async () => {
    const { spec, fails } = setup(
      [1, 2],
      async () => {
        throw new Error("offline。");
      },
      { 7: "other" },
    );
    const failure = await failureOf(spec.exec("p"));
    expect(failure.failedNumbers).toEqual([1, 2]);
    expect(fails()).toEqual({ 1: "offline。", 2: "offline。", 7: "other" });
    // 一部が反映された可能性があるため、一覧を取り直す。
    expect(failure.changed).toBe(true);
  });

  it("403は読み取り専用モードとして知らせる", async () => {
    const { spec } = setup([1, 2], async () => {
      throw new HttpError("forbidden", 403);
    });
    const failure = await failureOf(spec.exec("p"));
    expect(failure.changed).toBe(false);
    expect(failure.message).toBe(
      "読み取り専用モードのため変更できませんでした",
    );
    expect(failure.toast).toBe(
      "app: 読み取り専用モードのため、2件のマイルストーン・ラベルを変更できませんでした",
    );
  });
});
