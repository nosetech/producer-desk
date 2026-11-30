import { describe, expect, it } from "vitest";
import {
  ISSUE_CACHE_TTL_MS,
  appendIssuePage,
  invalidateIssueCache,
  issueTabKey,
  lookupIssueCache,
  reloadIssueTab,
  storeIssueCache,
  storeIssueTab,
  type IssueCacheEntry,
} from "./issueCache";
import type { InboxItem, ProjectIssue, ProjectIssuesPage } from "./types";

const issues = [{ number: 1 }] as unknown as ProjectIssue[];
const inbox = [{ number: 9 }] as unknown as InboxItem[];

function entry(
  over: Partial<Omit<IssueCacheEntry, "fetchedAt">> = {},
): Omit<IssueCacheEntry, "fetchedAt"> {
  return {
    tabs: { [issueTabKey("status:todo", "desc")]: tab(issues) },
    counts: { "status:todo": 1 },
    orphans: [],
    inbox,
    openMilestones: null,
    repoLabels: null,
    ...over,
  };
}

function tab(list: ProjectIssue[], hasMore = false) {
  return { issues: list, nextCursor: hasMore ? "C" : null, hasMore };
}

function nums(from: number, to: number): ProjectIssue[] {
  const out: ProjectIssue[] = [];
  for (let n = from; n >= to; n--) out.push({ number: n } as ProjectIssue);
  return out;
}

function page(
  list: ProjectIssue[],
  hasMore: boolean,
  cursor: string | null,
  total = 0,
): ProjectIssuesPage {
  return {
    repo: "a/b",
    status: "status:closed",
    sort: "desc",
    issues: list,
    next_cursor: cursor,
    has_more: hasMore,
    counts: { "status:closed": total },
  };
}

describe("issueCache", () => {
  it("キャッシュが無ければmiss", () => {
    expect(lookupIssueCache(new Map(), "a/b", 0).kind).toBe("miss");
  });

  it("TTL内はfresh、境界を超えるとstale", () => {
    const cache = new Map<string, IssueCacheEntry>();
    const e = entry();
    storeIssueCache(cache, "a/b", e, 1000);
    expect(lookupIssueCache(cache, "a/b", 1000 + ISSUE_CACHE_TTL_MS).kind).toBe(
      "fresh",
    );
    const stale = lookupIssueCache(cache, "a/b", 1001 + ISSUE_CACHE_TTL_MS);
    expect(stale.kind).toBe("stale");
    if (stale.kind === "stale") expect(stale.entry.tabs).toBe(e.tabs);
  });

  it("リポジトリごとに独立している", () => {
    const cache = new Map<string, IssueCacheEntry>();
    storeIssueCache(cache, "a/b", entry(), 0);
    expect(lookupIssueCache(cache, "a/c", 0).kind).toBe("miss");
  });

  it("invalidateは指定リポジトリのみ、省略時は全件破棄する", () => {
    const cache = new Map<string, IssueCacheEntry>();
    storeIssueCache(cache, "a/b", entry(), 0);
    storeIssueCache(cache, "a/c", entry(), 0);
    invalidateIssueCache(cache, "a/b");
    expect(lookupIssueCache(cache, "a/b", 0).kind).toBe("miss");
    expect(lookupIssueCache(cache, "a/c", 0).kind).toBe("fresh");
    invalidateIssueCache(cache);
    expect(cache.size).toBe(0);
  });

  it("再保存でfetchedAtが更新される", () => {
    const cache = new Map<string, IssueCacheEntry>();
    storeIssueCache(cache, "a/b", entry(), 0);
    storeIssueCache(cache, "a/b", entry(), 100_000);
    expect(lookupIssueCache(cache, "a/b", 100_000).kind).toBe("fresh");
  });

  it("タブ単位の保存は他のタブ・取得時刻を保ち、件数を更新する（issue #352）", () => {
    const cache = new Map<string, IssueCacheEntry>();
    storeIssueCache(cache, "a/b", entry(), 0);
    const key = issueTabKey("status:closed", "desc");
    storeIssueTab(cache, "a/b", key, tab(nums(93, 44), true), {
      "status:closed": 93,
    });
    const got = cache.get("a/b")!;
    expect(Object.keys(got.tabs)).toEqual([
      issueTabKey("status:todo", "desc"),
      key,
    ]);
    expect(got.counts).toEqual({ "status:closed": 93 });
    expect(got.fetchedAt).toBe(0);
  });

  it("プロジェクトのキャッシュが無ければタブ単位の保存はしない", () => {
    const cache = new Map<string, IssueCacheEntry>();
    storeIssueTab(cache, "a/b", "k", tab([]), null);
    expect(cache.size).toBe(0);
  });

  it("並び順ごとに別のキャッシュキーになる", () => {
    expect(issueTabKey("status:todo", "desc")).not.toBe(
      issueTabKey("status:todo", "asc"),
    );
  });
});

describe("appendIssuePage", () => {
  it("初回はページをそのまま持ち、続きがあればカーソルを保つ", () => {
    const t = appendIssuePage(undefined, page(nums(93, 44), true, "C1"));
    expect(t.issues).toHaveLength(50);
    expect(t.hasMore).toBe(true);
    expect(t.nextCursor).toBe("C1");
  });

  it("追加取得分を末尾に足し、続きが無ければカーソルを消す", () => {
    const first = appendIssuePage(undefined, page(nums(93, 44), true, "C1"));
    const t = appendIssuePage(first, page(nums(43, 1), false, "C2"));
    expect(t.issues.map((i) => i.number)).toEqual(
      nums(93, 1).map((i) => i.number),
    );
    expect(t.hasMore).toBe(false);
    expect(t.nextCursor).toBeNull();
  });

  it("取得の合間に順序が変わって重複したissueは追加しない", () => {
    const first = appendIssuePage(undefined, page(nums(3, 2), true, "C1"));
    const t = appendIssuePage(first, page(nums(2, 1), false, null));
    expect(t.issues.map((i) => i.number)).toEqual([3, 2, 1]);
  });
});

describe("reloadIssueTab", () => {
  it("表示中の件数に届くまでページを辿る", async () => {
    const cursors: (string | null)[] = [];
    const pages: Record<string, ProjectIssuesPage> = {
      first: page(nums(120, 71), true, "C1", 120),
      C1: page(nums(70, 21), true, "C2", 120),
      C2: page(nums(20, 1), false, null, 120),
    };
    const { tab: t, counts } = await reloadIssueTab(async (cursor) => {
      cursors.push(cursor);
      return pages[cursor ?? "first"];
    }, 101);
    expect(cursors).toEqual([null, "C1", "C2"]);
    expect(t.issues).toHaveLength(120);
    expect(counts).toEqual({ "status:closed": 120 });
  });

  it("先頭ページで足りれば続きを取得しない", async () => {
    const cursors: (string | null)[] = [];
    const { tab: t } = await reloadIssueTab(async (cursor) => {
      cursors.push(cursor);
      return page(nums(93, 44), true, "C1");
    }, 50);
    expect(cursors).toEqual([null]);
    expect(t.hasMore).toBe(true);
  });

  it("途中のページで失敗したら部分的な結果を返さず例外にする", async () => {
    await expect(
      reloadIssueTab(async (cursor) => {
        if (cursor) throw new Error("boom");
        return page(nums(93, 44), true, "C1");
      }, 100),
    ).rejects.toThrow("boom");
  });
});
