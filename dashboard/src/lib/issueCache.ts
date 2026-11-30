import type {
  InboxItem,
  IssueCounts,
  ProjectIssue,
  ProjectIssuesPage,
} from "./types";

/** この時間内のキャッシュは新鮮とみなし、取得せずにそのまま表示する。 */
export const ISSUE_CACHE_TTL_MS = 60_000;

/** 1回の取得で読み込む件数（オーケストレータ側の上限と同じ、issue #352）。 */
export const ISSUE_PAGE_SIZE = 50;

/**
 * 状態タブ1つ分の取得済みissue（issue #352）。サーバーが並べ替えた順に、取得したページを
 * 末尾へ連結して持つ。
 */
export interface IssueTabCache {
  issues: ProjectIssue[];
  /** 続きを取得するカーソル。続きが無ければ`null`。 */
  nextCursor: string | null;
  hasMore: boolean;
}

export interface IssueCacheEntry {
  /** 取得済みの状態タブ。キーは`issueTabKey(状態, 並び順)`。 */
  tabs: Record<string, IssueTabCache>;
  /** 状態タブごとの全件数。未取得は`null`。 */
  counts: IssueCounts | null;
  /** 停止の可能性があるissue（プロジェクト単位の再取得から抽出、issue #50）。 */
  orphans: ProjectIssue[];
  inbox: InboxItem[];
  /** オープン中マイルストーン。`null`は未取得・取得失敗（絞り込まない）。 */
  openMilestones: string[] | null;
  /** 変更UIの選択肢となるラベル（状態ラベル除く、issue #305）。`null`は未取得・取得失敗。 */
  repoLabels: string[] | null;
  fetchedAt: number;
}

/** キャッシュ参照の結果。`fresh`=TTL内、`stale`=TTL超過（表示しつつ再取得）、`miss`=なし。 */
export type IssueCacheLookup =
  | { kind: "fresh"; entry: IssueCacheEntry }
  | { kind: "stale"; entry: IssueCacheEntry }
  | { kind: "miss" };

/** 状態タブのキャッシュキー。サーバー側で並べ替えるため、並び順もキーに含める。 */
export function issueTabKey(status: string, sort: "desc" | "asc"): string {
  return `${status}|${sort}`;
}

export function lookupIssueCache(
  cache: ReadonlyMap<string, IssueCacheEntry>,
  repo: string,
  now: number,
  ttlMs: number = ISSUE_CACHE_TTL_MS,
): IssueCacheLookup {
  const entry = cache.get(repo);
  if (!entry) return { kind: "miss" };
  return now - entry.fetchedAt <= ttlMs
    ? { kind: "fresh", entry }
    : { kind: "stale", entry };
}

export function storeIssueCache(
  cache: Map<string, IssueCacheEntry>,
  repo: string,
  entry: Omit<IssueCacheEntry, "fetchedAt">,
  now: number,
): void {
  cache.set(repo, { ...entry, fetchedAt: now });
}

/**
 * 状態タブのキャッシュだけを差し替える（タブの初回取得・「さらに読み込む」）。プロジェクト
 * 単位の取得時刻（TTL判定）は変えない。プロジェクトのキャッシュが無ければ何もしない。
 */
export function storeIssueTab(
  cache: Map<string, IssueCacheEntry>,
  repo: string,
  key: string,
  tab: IssueTabCache,
  counts: IssueCounts | null,
): void {
  const entry = cache.get(repo);
  if (!entry) return;
  cache.set(repo, {
    ...entry,
    tabs: { ...entry.tabs, [key]: tab },
    counts: counts ?? entry.counts,
  });
}

/** repo省略時は全リポジトリ分を破棄する。 */
export function invalidateIssueCache(
  cache: Map<string, IssueCacheEntry>,
  repo?: string,
): void {
  if (repo === undefined) cache.clear();
  else cache.delete(repo);
}

/** 取得したページを、状態タブのキャッシュの末尾に追加する（同じissueは後から来た方で置き換えない）。 */
export function appendIssuePage(
  tab: IssueTabCache | undefined,
  page: ProjectIssuesPage,
): IssueTabCache {
  const prev = tab?.issues ?? [];
  const seen = new Set(prev.map((i) => i.number));
  return {
    issues: [...prev, ...page.issues.filter((i) => !seen.has(i.number))],
    nextCursor: page.has_more ? page.next_cursor : null,
    hasMore: page.has_more && page.next_cursor !== null,
  };
}

/**
 * 状態タブを先頭から取得し直す。表示中の件数（`minCount`）に届くか続きが無くなるまで
 * ページを辿る（定期更新・手動更新で「さらに読み込む」で増やした分が消えないように）。
 * 途中のページで失敗した場合は例外をそのまま投げ、部分的な結果は返さない。
 */
export async function reloadIssueTab(
  fetchPage: (cursor: string | null) => Promise<ProjectIssuesPage>,
  minCount: number,
): Promise<{
  tab: IssueTabCache;
  /** 先頭ページ（inbox・マイルストーン・ラベルを含む）。 */
  first: ProjectIssuesPage;
  /** 最後に取得したページの件数（最新）。 */
  counts: IssueCounts;
}> {
  const first = await fetchPage(null);
  let tab = appendIssuePage(undefined, first);
  let counts = first.counts;
  while (tab.hasMore && tab.issues.length < minCount && tab.nextCursor) {
    const page = await fetchPage(tab.nextCursor);
    tab = appendIssuePage(tab, page);
    counts = page.counts;
  }
  return { tab, first, counts };
}
