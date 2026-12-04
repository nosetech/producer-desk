import { describe, expect, it } from "vitest";
import {
  DEFAULT_FILTER,
  FILTER_ALL,
  FILTER_ORPHAN,
  buildFilterOptions,
  buildMetaFilterOptions,
  canMarkTodo,
  filterByMeta,
  filterStatusKey,
  issueFooterText,
} from "./issueList";
import type { ProjectIssue } from "./types";

function issue(over: Partial<ProjectIssue>): ProjectIssue {
  return {
    number: 1,
    label: "status:todo",
    is_orphaned: false,
    ...over,
  } as ProjectIssue;
}

describe("buildFilterOptions", () => {
  it("「すべて」は「完了」の右隣（末尾）に並ぶ", () => {
    const keys = buildFilterOptions({}, 0, false).map((o) => o.key);
    expect(keys).toEqual([
      "status:todo",
      "status:in-progress",
      "needs-human-decision",
      "status:in-review",
      "untagged",
      "status:closed",
      FILTER_ALL,
    ]);
  });

  it("孤立issueがあれば「停止の可能性」が未着手の前に来る", () => {
    const keys = buildFilterOptions({}, 1, false).map((o) => o.key);
    expect(keys[0]).toBe(FILTER_ORPHAN);
    expect(keys[keys.length - 1]).toBe(FILTER_ALL);
  });

  it("件数はサーバーの全件数を使い、「すべて」は完了の表示で切り替える（issue #352）", () => {
    const counts = { "status:closed": 93, open: 10, all: 103 };
    const hidden = buildFilterOptions(counts, 0, false);
    expect(hidden.find((o) => o.key === "status:closed")?.count).toBe(93);
    expect(hidden.find((o) => o.key === FILTER_ALL)?.count).toBe(10);
    expect(hidden.find((o) => o.key === "status:todo")?.count).toBe(0);
    const shown = buildFilterOptions(counts, 0, true);
    expect(shown.find((o) => o.key === FILTER_ALL)?.count).toBe(103);
  });

  it("件数が未取得なら0", () => {
    expect(buildFilterOptions(null, 0, false).every((o) => o.count === 0)).toBe(
      true,
    );
  });

  it("初期フィルタは未着手", () => {
    expect(DEFAULT_FILTER).toBe("status:todo");
  });
});

describe("buildMetaFilterOptions", () => {
  const issues = [
    issue({ number: 1, milestone: "v1", tags: ["bug", "enhancement"] }),
    issue({ number: 2, milestone: "v1", tags: ["bug"] }),
    issue({ number: 3, milestone: null }),
  ];

  it("件数付きで返し、tags未設定の古いデータも扱える", () => {
    expect(buildMetaFilterOptions(issues)).toEqual({
      milestones: [{ value: "v1", count: 2 }],
      tags: [
        { value: "bug", count: 2 },
        { value: "enhancement", count: 1 },
      ],
    });
  });

  it("選択肢は全体から決め、件数は渡した一覧（状態フィルタ後）で数える", () => {
    expect(buildMetaFilterOptions(issues, [issues[1]])).toEqual({
      milestones: [{ value: "v1", count: 1 }],
      tags: [
        { value: "bug", count: 1 },
        { value: "enhancement", count: 0 },
      ],
    });
  });

  it("オープン中のマイルストーンだけを選択肢にする（issue #308）", () => {
    const withClosed = [
      issue({ number: 1, milestone: "v1" }),
      issue({ number: 2, milestone: "v2" }),
      issue({ number: 3, milestone: "old" }),
    ];
    expect(
      buildMetaFilterOptions(withClosed, withClosed, ["v1", "v2"]).milestones,
    ).toEqual([
      { value: "v1", count: 1 },
      { value: "v2", count: 1 },
    ]);
    expect(
      buildMetaFilterOptions(withClosed, withClosed, []).milestones,
    ).toEqual([]);
  });

  it("オープン中一覧がnull（取得失敗）なら絞り込まない", () => {
    const withClosed = [
      issue({ number: 1, milestone: "v1" }),
      issue({ number: 3, milestone: "old" }),
    ];
    expect(
      buildMetaFilterOptions(withClosed, withClosed, null).milestones.map(
        (m) => m.value,
      ),
    ).toEqual(["old", "v1"]);
  });

  it("マイルストーン・タグが無ければ空", () => {
    expect(buildMetaFilterOptions([issue({})])).toEqual({
      milestones: [],
      tags: [],
    });
  });
});

describe("filterByMeta", () => {
  const issues = [
    issue({ number: 1, milestone: "v1", tags: ["bug"] }),
    issue({ number: 2, milestone: "v1", tags: ["enhancement"] }),
    issue({ number: 3, milestone: "v2", tags: ["bug", "enhancement"] }),
    issue({ number: 4 }),
  ];
  const nums = (rows: ProjectIssue[]) => rows.map((i) => i.number);

  it("選択0件なら絞り込まない（OR/ANDとも）", () => {
    expect(nums(filterByMeta(issues, [], [], "or"))).toEqual([1, 2, 3, 4]);
    expect(nums(filterByMeta(issues, [], [], "and"))).toEqual([1, 2, 3, 4]);
  });

  it("ORは選択のいずれかに該当するissueを残す", () => {
    expect(nums(filterByMeta(issues, ["v2"], ["bug"], "or"))).toEqual([1, 3]);
    expect(nums(filterByMeta(issues, ["v1", "v2"], [], "or"))).toEqual([
      1, 2, 3,
    ]);
  });

  it("ANDは選択のすべてに該当するissueを残す", () => {
    expect(nums(filterByMeta(issues, ["v1"], ["bug"], "and"))).toEqual([1]);
    expect(
      nums(filterByMeta(issues, [], ["bug", "enhancement"], "and")),
    ).toEqual([3]);
  });

  it("ANDで複数のマイルストーンを選ぶと0件になる", () => {
    expect(filterByMeta(issues, ["v1", "v2"], [], "and")).toEqual([]);
  });

  it("1つだけの選択はOR/ANDで結果が同じ", () => {
    expect(nums(filterByMeta(issues, [], ["bug"], "and"))).toEqual(
      nums(filterByMeta(issues, [], ["bug"], "or")),
    );
  });
});

describe("filterStatusKey", () => {
  it("状態フィルタをサーバーの状態タブに対応させる（issue #352）", () => {
    expect(filterStatusKey("status:todo", false)).toBe("status:todo");
    expect(filterStatusKey("untagged", true)).toBe("untagged");
    expect(filterStatusKey(FILTER_ALL, false)).toBe("open");
    expect(filterStatusKey(FILTER_ALL, true)).toBe("all");
    expect(filterStatusKey(FILTER_ORPHAN, false)).toBeNull();
  });
});

describe("issueFooterText", () => {
  const base = {
    shown: 50,
    fetched: 50,
    total: 93,
    hasMore: true,
    metaSelected: false,
    hiddenDone: "",
  };

  it("未取得分があれば「取得済み / 全件数」", () => {
    expect(issueFooterText(base)).toEqual({
      text: "50 / 93 件を表示",
      note: null,
    });
  });

  it("全件取得済みなら従来どおり", () => {
    expect(
      issueFooterText({ ...base, shown: 93, fetched: 93, hasMore: false }),
    ).toEqual({ text: "93 件を表示", note: null });
    expect(
      issueFooterText({
        ...base,
        shown: 3,
        fetched: 93,
        hasMore: false,
        metaSelected: true,
      }).text,
    ).toBe("3 件を表示 · マイルストーン/タグで絞り込み中");
  });

  it("絞り込み中で未取得分があれば、表示件数・取得済み件数と注記を出す", () => {
    expect(
      issueFooterText({
        ...base,
        shown: 12,
        metaSelected: true,
        hiddenDone: " · 完了 93 件は非表示",
      }),
    ).toEqual({
      text: "12 件を表示（取得済み 50 / 93 件） · 完了 93 件は非表示",
      note: " · 取得済みの issue のみ絞り込み中",
    });
  });
});

describe("canMarkTodo", () => {
  it("OPENで状態ラベルが無いissueだけが対象", () => {
    expect(canMarkTodo(issue({ label: null, state: "OPEN" }))).toBe(true);
  });

  it("状態ラベル付き・クローズ済みは対象外", () => {
    expect(canMarkTodo(issue({ label: "status:todo", state: "OPEN" }))).toBe(
      false,
    );
    expect(
      canMarkTodo(issue({ label: "status:in-progress", state: "OPEN" })),
    ).toBe(false);
    expect(canMarkTodo(issue({ label: "status:closed", state: "CLOSED" }))).toBe(
      false,
    );
    expect(canMarkTodo(issue({ label: null, state: "CLOSED" }))).toBe(false);
  });
});
