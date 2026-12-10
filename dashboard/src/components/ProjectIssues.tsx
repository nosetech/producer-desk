"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { blurAfterPointerClick } from "@/lib/blurAfterPointerClick";
import {
  fetchIssueDetail,
  fetchProjectIssuesPage,
  HttpError,
  patchIssuesMeta,
  postMarkTodo,
  postRefreshProject,
} from "@/lib/api";
import {
  ISSUE_PAGE_SIZE,
  appendIssuePage,
  issueTabKey,
  reloadIssueTab,
  type IssueTabCache,
} from "@/lib/issueCache";
import { replyQuoteSource } from "@/lib/comment";
import {
  DEFAULT_FILTER,
  FILTER_ALL,
  FILTER_ORPHAN,
  buildFilterOptions,
  buildMetaFilterOptions,
  canMarkTodo,
  filterByMeta,
  filterIssues,
  filterStatusKey,
  formatAbsoluteTime,
  isClosed,
  issueFooterText,
  issueStatusKey,
  issueStatusText,
  type MatchMode,
} from "@/lib/issueList";
import {
  pruneSelection,
  selectAllState,
  toggleSelectAll,
  toggleSelected,
  type MetaDraft,
} from "@/lib/issueMeta";
import { BulkBar, IssueMetaCell, WarnTriangle } from "./BulkEdit";
import { MetaFilter } from "./MetaFilter";
import {
  DEFAULT_COLUMN_WIDTHS,
  MARK_TODO_ACTIONS_WIDTH,
  columnsToTemplate,
  loadColumnWidths,
  resizeColumn,
  saveColumnWidths,
  type ColumnWidths,
  type ResizableColumn,
  withMinActionsWidth,
} from "@/lib/issueColumns";
import { MarkTodoButton, MarkTodoDialog } from "./MarkTodo";
import { shortRepoName } from "@/lib/projectStatus";
import {
  ariaKeyShortcuts,
  cursorOrder,
  relocateCursor,
  stepIndex,
  type IssueListAction,
} from "@/lib/shortcuts";
import { useIssueListShortcuts } from "@/lib/useIssueListShortcuts";
import { projectDotColorVar, statusCountMeta } from "@/lib/status";
import { formatRelativeTime } from "@/lib/time";
import type {
  InboxItem,
  IssueCounts,
  IssueStatusFilter,
  ProjectIssue,
} from "@/lib/types";
import { busyIssueNumbers, findIssueJob, type Job } from "@/lib/jobs";
import {
  buildMetaJobSpec,
  failMarkText,
  filterIssueFails,
} from "@/lib/metaJob";
import { sortInbox } from "@/lib/inbox";
import { useApp } from "./AppContext";
import { DispatchDiagnosisSlot } from "./DispatchDiagnosis";
import JobStatus from "./JobStatus";
import InboxSection from "./InboxSection";
import { ExternalLinkIcon, PlusIcon, WarningIcon } from "./Icons";
import RefreshButton from "./RefreshButton";
import EnterKbd from "./EnterKbd";
import ShortcutGuide, { type EnterHint } from "./ShortcutGuide";
import SyncAgo from "./SyncAgo";
import diagStyles from "./DispatchDiagnosis.module.css";
import styles from "./ProjectIssues.module.css";

const SKELETON_WIDTHS = [62, 48, 70, 40, 56, 44];

type LoadState = "loading" | "ready" | "error";
// initial: 初回表示・プロジェクト切替・エラー画面の再試行（スケルトン表示）。
// manual: 再取得ボタン（一覧を残しボタンのみ読み込み中表示、失敗はToast）。
// poll: 30秒ごとの定期更新、およびTTL超過キャッシュ表示時のバックグラウンド再取得（一覧を残し、失敗は無視）。
type FetchMode = "initial" | "manual" | "poll";

function orphanNote(updatedAt: string): string {
  const ago = formatRelativeTime(updatedAt);
  return `${ago.endsWith("前") ? ago.slice(0, -1) : ago} 進捗なし`;
}

function StatusBadge({ issue }: { issue: ProjectIssue }) {
  const key = issueStatusKey(issue);
  const meta = statusCountMeta(key);
  return (
    <span
      className={`${styles.badge} ${key === "untagged" ? styles.badgeUntagged : ""}`}
      style={{
        background: `var(${meta.bgVar})`,
        color: `var(${meta.colorVar})`,
      }}
    >
      <span className={styles.badgeDot} />
      {issueStatusText(key)}
    </span>
  );
}

function ReplyIcon({ size }: { size: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2.2"
      strokeLinecap="round"
      strokeLinejoin="round"
      style={{ flex: "none" }}
      aria-hidden="true"
    >
      <path d="M9 17 4 12l5-5" />
      <path d="M4 12h11a5 5 0 0 1 0 10" />
    </svg>
  );
}

function CommentIcon({ size }: { size: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2.1"
      strokeLinecap="round"
      strokeLinejoin="round"
      style={{ flex: "none" }}
      aria-hidden="true"
    >
      <path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12Z" />
    </svg>
  );
}

/**
 * カーソル行の印（`data-cursor-target`）が付いた要素のうち表示中のもの。issueの行はPC用の行と
 * モバイル用のカードの両方に印があるため、表示中の方を返す（issue #322 / #339）。
 */
function visibleCursorElement(num: number): HTMLElement | undefined {
  return [
    ...document.querySelectorAll<HTMLElement>(`[data-cursor-target="${num}"]`),
  ].find((el) => el.offsetParent !== null);
}

const NO_FAILS: Readonly<Record<number, string>> = {};

export default function ProjectIssues({ repo }: { repo: string }) {
  const {
    state,
    repos,
    refresh,
    showToast,
    openReply,
    openNewTask,
    lookupIssues,
    storeIssues,
    storeIssuesTab,
    issueCacheEpoch,
    settings,
    jobs,
    startJob,
    retryJob,
    dismissJob,
    issueFails,
    updateIssueFails,
    composerOpen,
  } = useApp();
  const router = useRouter();
  // キャッシュ（issue #198）があればスケルトンを挟まず即時表示する。ページは`key={repo}`で
  // プロジェクトごとにマウントし直されるため、前プロジェクトの一覧が残ることはない。
  const [initialCache] = useState(() => lookupIssues(repo));
  const [load, setLoad] = useState<LoadState>(
    initialCache.kind === "miss" ? "loading" : "ready",
  );
  // 状態タブごとの取得済みissue（issue #352）。キーは`issueTabKey(状態, 並び順)`。
  const [tabs, setTabs] = useState<Record<string, IssueTabCache>>(
    initialCache.kind === "miss" ? {} : initialCache.entry.tabs,
  );
  // 状態タブごとの全件数（サーバーが返す値、issue #352）。
  const [counts, setCounts] = useState<IssueCounts | null>(
    initialCache.kind === "miss" ? null : initialCache.entry.counts,
  );
  // 停止の可能性があるissue（プロジェクト単位の再取得の結果から抽出）。
  const [orphans, setOrphans] = useState<ProjectIssue[]>(
    initialCache.kind === "miss" ? [] : initialCache.entry.orphans,
  );
  // 状態タブの初回取得の状態（取得中・失敗）。取得済みのタブはキーを持たない。
  const [tabLoad, setTabLoad] = useState<Record<string, "loading" | "error">>(
    {},
  );
  // 「さらに読み込む」の状態（読み込み中・失敗）。
  const [moreState, setMoreState] = useState<
    Record<string, "loading" | "error">
  >({});
  // OPENなinbox項目（issue #288）。一覧と同じ再取得で更新する。
  const [inbox, setInbox] = useState<InboxItem[]>(
    initialCache.kind === "miss" ? [] : initialCache.entry.inbox,
  );
  // オープン中マイルストーン（issue #308）。`null`は未取得・取得失敗で、絞り込まない。
  const [openMilestones, setOpenMilestones] = useState<string[] | null>(
    initialCache.kind === "miss" ? null : initialCache.entry.openMilestones,
  );
  // 変更UIの選択肢となるラベル（状態ラベル除く、issue #305）。
  const [repoLabels, setRepoLabels] = useState<string[] | null>(
    initialCache.kind === "miss" ? null : initialCache.entry.repoLabels,
  );
  // 行頭チェックボックスの選択、個別編集ポップオーバーを開いている行（issue #305）。
  // プロジェクト切替は`key={repo}`で初期化される。更新に失敗した行のエラー（`failMap`）は
  // 切替後も残すためAppShellが持つ（issue #364）。
  const [selected, setSelected] = useState<ReadonlySet<number>>(
    () => new Set(),
  );
  const failMap = issueFails[repo] ?? NO_FAILS;
  const setFailMap = useCallback(
    (
      update: (
        prev: Readonly<Record<number, string>>,
      ) => Record<number, string>,
    ) => updateIssueFails(repo, update),
    [repo, updateIssueFails],
  );
  const [editingNum, setEditingNum] = useState<number | null>(null);
  // キーボード操作用のカーソル行（issue番号、issue #322）。チェックボックスの選択とは別。
  // inbox（issue #288）とissue一覧の行を1本の並びとして持つ（issue #339）。
  const [cursorNum, setCursorNum] = useState<number | null>(null);
  // inboxセクションの開閉。折りたたみ中はinbox項目をカーソルの並びに含めない（issue #339）。
  const [inboxOpen, setInboxOpen] = useState(true);
  // 「計画する」を押せる（`Enter`が効く）inbox項目。ショートカットガイドの表示に使う。
  const [plannable, setPlannable] = useState<number[]>([]);
  const prevOrderRef = useRef<number[]>([]);
  const [errorMessage, setErrorMessage] = useState("");
  const [filter, setFilter] = useState<string>(DEFAULT_FILTER);
  const [showDone, setShowDone] = useState(false);
  // マイルストーン/タグのフィルタ（issue #303）。プロジェクト切替は`key={repo}`で初期化される。
  const [metaMilestones, setMetaMilestones] = useState<string[]>([]);
  const [metaTags, setMetaTags] = useState<string[]>([]);
  const [metaMode, setMetaMode] = useState<MatchMode>("or");
  const [metaNotice, setMetaNotice] = useState<string | null>(null);
  const [sort, setSort] = useState<"desc" | "asc">("desc");
  // 表示中の状態タブ（「停止の可能性」はサーバーから取得しないため`null`）。
  const activeStatus = filterStatusKey(filter, showDone);
  const activeKey = activeStatus ? issueTabKey(activeStatus, sort) : null;
  // 非同期処理の完了時点の最新値を参照するため、描画のたびに更新する。
  const tabsRef = useRef(tabs);
  tabsRef.current = tabs;
  const countsRef = useRef(counts);
  countsRef.current = counts;
  const activeRef = useRef({ status: activeStatus, sort });
  activeRef.current = { status: activeStatus, sort };
  const [columns, setColumns] = useState<ColumnWidths>(DEFAULT_COLUMN_WIDTHS);
  const columnsRef = useRef(columns);
  columnsRef.current = columns;
  // 「todoにする」の表示で操作列を広げているときの最小幅（issue #357）。列幅の変更は
  // 表示中の幅を基準にし、拡幅分は保存値に含めない。
  const actionsMinRef = useRef(0);
  const listPanelRef = useRef<HTMLDivElement>(null);
  const [refreshing, setRefreshing] = useState(false);
  // 「返信する」押下後、引用用のコメント・本文を取得中のissue番号（issue #231）。
  const [replyLoading, setReplyLoading] = useState<ReadonlySet<number>>(
    () => new Set(),
  );
  // 「todoにする」（issue #357）の確認ダイアログ対象と、status:todoを付与中のissue番号。
  const [markTodoTarget, setMarkTodoTarget] = useState<{
    number: number;
    title: string;
  } | null>(null);
  const [markTodoBusy, setMarkTodoBusy] = useState<ReadonlySet<number>>(
    () => new Set(),
  );
  const requestSeq = useRef(0);
  const restartPoll = useRef<() => void>(() => {});

  const openReplyWithQuote = useCallback(
    async (issueNumber: number, title: string) => {
      setReplyLoading((prev) => new Set(prev).add(issueNumber));
      try {
        const source = replyQuoteSource(
          await fetchIssueDetail(repo, issueNumber),
        );
        openReply(
          repo,
          issueNumber,
          title,
          source?.comments,
          source?.isIssueBody,
        );
      } catch (e) {
        // 引用なしでも返信UIは開けるようにし、指示自体はブロックしない。
        const message = e instanceof Error ? e.message : "不明なエラー";
        showToast(`コメントの取得に失敗しました: ${message}`, true);
        openReply(repo, issueNumber, title);
      } finally {
        setReplyLoading((prev) => {
          const next = new Set(prev);
          next.delete(issueNumber);
          return next;
        });
      }
    },
    [repo, openReply, showToast],
  );

  // ラベル（状態）別件数・更新時刻・inbox・停止の可能性も最新化するため、オーケストレータの
  // プロジェクト単位再取得（issue #197）で当該リポジトリ分のStateStoreを更新してから
  // `refresh()` でダッシュボード側のstateに反映する。一覧は表示中の状態タブだけを先頭から
  // 取り直し（「さらに読み込む」で増やした件数までページを辿る）、他のタブのキャッシュは
  // 破棄して次に開いたときに取り直す（issue #352）。
  const fetchIssues = useCallback(
    (mode: FetchMode) => {
      const seq = ++requestSeq.current;
      if (mode === "initial") setLoad("loading");
      if (mode === "manual") setRefreshing(true);
      const { status, sort: sortDir } = activeRef.current;
      const key = status ? issueTabKey(status, sortDir) : null;
      const minCount = key ? (tabsRef.current[key]?.issues.length ?? 0) : 0;
      return Promise.all([
        postRefreshProject(repo).then(async (data) => {
          if (seq === requestSeq.current) await refresh();
          return data;
        }),
        status
          ? reloadIssueTab(
              (cursor) => fetchProjectIssuesPage(repo, status, sortDir, cursor),
              minCount,
            )
          : Promise.resolve(null),
      ])
        .then(([data, reloaded]) => {
          if (seq !== requestSeq.current) return;
          const nextTabs: Record<string, IssueTabCache> =
            key && reloaded ? { [key]: reloaded.tab } : {};
          const nextCounts = reloaded?.counts ?? countsRef.current;
          const nextOrphans = data.issues.filter((i) => i.is_orphaned);
          const nextInbox = data.inbox ?? [];
          const nextMilestones = data.open_milestones ?? null;
          const nextLabels = data.labels ?? null;
          storeIssues(repo, {
            tabs: nextTabs,
            counts: nextCounts,
            orphans: nextOrphans,
            inbox: nextInbox,
            openMilestones: nextMilestones,
            repoLabels: nextLabels,
          });
          setTabs(nextTabs);
          setCounts(nextCounts);
          setOrphans(nextOrphans);
          setInbox(nextInbox);
          setOpenMilestones(nextMilestones);
          setRepoLabels(nextLabels);
          setTabLoad({});
          setMoreState({});
          setLoad("ready");
          // 手動再取得の直後に定期更新が重ならないよう、タイマーを仕切り直す。
          if (mode === "manual") restartPoll.current();
        })
        .catch((e) => {
          if (seq !== requestSeq.current) return;
          const message =
            e instanceof Error ? e.message : "issueの取得に失敗しました";
          if (mode === "initial") {
            setErrorMessage(message);
            setLoad("error");
          } else if (mode === "manual") {
            // 表示中の一覧は残したまま通知する。
            showToast(`再取得に失敗しました: ${message}`);
          }
          // 定期更新の失敗では、表示中の一覧を消さずに残す。
        })
        .finally(() => {
          if (seq === requestSeq.current) setRefreshing(false);
        });
    },
    [repo, refresh, showToast, storeIssues],
  );

  // 状態タブを初めて開いたときに先頭の50件を取得する（issue #352）。
  const loadTab = useCallback(
    (status: IssueStatusFilter, sortDir: "desc" | "asc") => {
      const key = issueTabKey(status, sortDir);
      setTabLoad((prev) => ({ ...prev, [key]: "loading" }));
      fetchProjectIssuesPage(repo, status, sortDir)
        .then((page) => {
          const tab = appendIssuePage(undefined, page);
          storeIssuesTab(repo, key, tab, page.counts);
          setTabs((prev) => ({ ...prev, [key]: tab }));
          setCounts(page.counts);
          setTabLoad((prev) => {
            const next = { ...prev };
            delete next[key];
            return next;
          });
        })
        .catch((e) => {
          setErrorMessage(
            e instanceof Error ? e.message : "issueの取得に失敗しました",
          );
          setTabLoad((prev) => ({ ...prev, [key]: "error" }));
        });
    },
    [repo, storeIssuesTab],
  );

  // 表示中の状態タブの続きを最大50件取得し、一覧の末尾に追加する（issue #352）。
  const loadMore = () => {
    if (!activeStatus || !activeKey) return;
    const key = activeKey;
    const status = activeStatus;
    const tab = tabs[key];
    if (!tab?.nextCursor || moreState[key] === "loading") return;
    setMoreState((prev) => ({ ...prev, [key]: "loading" }));
    const clear = () =>
      setMoreState((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
    fetchProjectIssuesPage(repo, status, sort, tab.nextCursor)
      .then((page) => {
        // 取得中に再取得でタブが差し替わっていたら、古いカーソルの結果は捨てる。
        if (tabsRef.current[key] !== tab) return clear();
        const next = appendIssuePage(tab, page);
        storeIssuesTab(repo, key, next, page.counts);
        setTabs((prev) => ({ ...prev, [key]: next }));
        setCounts(page.counts);
        clear();
      })
      .catch(() => setMoreState((prev) => ({ ...prev, [key]: "error" })));
  };

  // SSRとのハイドレーション不一致を避けるため、保存済みの列幅はマウント後に反映する。
  useEffect(() => {
    setColumns(loadColumnWidths());
  }, []);

  const startColumnResize = useCallback(
    (key: ResizableColumn, edge: "left" | "right") =>
      (e: React.PointerEvent<HTMLSpanElement>) => {
        e.preventDefault();
        const handle = e.currentTarget;
        handle.setPointerCapture(e.pointerId);
        const startX = e.clientX;
        const display = () =>
          withMinActionsWidth(columnsRef.current, actionsMinRef.current);
        const startWidth = display()[key];
        const containerWidth = listPanelRef.current?.clientWidth ?? 0;
        // 左端のハンドルは左へ動かすほど列が広がる（タイトル列が縮む）。
        const sign = edge === "right" ? 1 : -1;
        const onMove = (ev: PointerEvent) => {
          const resized = resizeColumn(
            display(),
            key,
            startWidth + sign * (ev.clientX - startX),
            containerWidth,
          );
          const next =
            key === "actions"
              ? resized
              : { ...resized, actions: columnsRef.current.actions };
          columnsRef.current = next;
          setColumns(next);
        };
        const onEnd = () => {
          handle.removeEventListener("pointermove", onMove);
          handle.removeEventListener("pointerup", onEnd);
          handle.removeEventListener("pointercancel", onEnd);
          saveColumnWidths(columnsRef.current);
        };
        handle.addEventListener("pointermove", onMove);
        handle.addEventListener("pointerup", onEnd);
        handle.addEventListener("pointercancel", onEnd);
      },
    [],
  );

  const resetColumn = useCallback((key: ResizableColumn) => {
    setColumns((c) => {
      const next = { ...c, [key]: DEFAULT_COLUMN_WIDTHS[key] };
      saveColumnWidths(next);
      return next;
    });
  }, []);

  const columnHandle = (key: ResizableColumn, edge: "left" | "right") => (
    <span
      className={`${styles.resizeHandle} ${edge === "left" ? styles.resizeHandleLeft : styles.resizeHandleRight}`}
      role="separator"
      aria-orientation="vertical"
      aria-label="列幅を変更（ダブルクリックで既定に戻す）"
      onPointerDown={startColumnResize(key, edge)}
      onDoubleClick={() => resetColumn(key)}
    />
  );

  useEffect(() => {
    try {
      localStorage.setItem("issueProject", repo);
    } catch {}
    // TTL内のキャッシュは取得せず表示のみ、TTL超過は表示しつつ静かに再取得、無ければ従来通り。
    // 手動再取得（fetchIssues("manual")）は常にキャッシュを無視して取得する。
    const cached = lookupIssues(repo);
    if (cached.kind === "miss") fetchIssues("initial");
    else if (cached.kind === "stale") fetchIssues("poll");
  }, [repo, fetchIssues, lookupIssues]);

  // 書き込み系操作（返信・承認・新規作成等）の後はキャッシュが破棄されるため、表示中の一覧も
  // 取り直して実状態との乖離を防ぐ（issue #352）。
  const epochRef = useRef(issueCacheEpoch);
  useEffect(() => {
    if (epochRef.current === issueCacheEpoch) return;
    epochRef.current = issueCacheEpoch;
    void fetchIssues("poll");
  }, [issueCacheEpoch, fetchIssues]);

  // 状態タブ・並び順を切り替えたとき、そのタブのキャッシュが無ければ取得する。キャッシュが
  // あれば再取得しない。プロジェクト単位の取得中はそちらが表示中のタブも取得する。
  useEffect(() => {
    if (load !== "ready" || !activeStatus || !activeKey) return;
    if (tabs[activeKey] || tabLoad[activeKey]) return;
    loadTab(activeStatus, sort);
  }, [load, activeStatus, activeKey, sort, tabs, tabLoad, loadTab]);

  useEffect(() => {
    let interval: ReturnType<typeof setInterval>;
    const start = () => {
      clearInterval(interval);
      interval = setInterval(
        () => fetchIssues("poll"),
        settings.pollIntervalMs,
      );
    };
    restartPoll.current = start;
    start();
    return () => clearInterval(interval);
  }, [fetchIssues, settings.pollIntervalMs]);

  const activeTab = activeKey ? tabs[activeKey] : undefined;
  const tabState = activeKey ? tabLoad[activeKey] : undefined;
  // 表示中の状態タブの取得状態。「停止の可能性」はプロジェクト単位の取得結果をそのまま使う。
  const listLoading =
    load === "loading" ||
    (load === "ready" &&
      activeKey !== null &&
      !activeTab &&
      tabState !== "error");
  const listError =
    load === "error" ||
    (load === "ready" && activeKey !== null && tabState === "error");
  const ready = load === "ready" && (activeKey === null || !!activeTab);
  // 取得済みのissue（全タブ＋停止の可能性）。選択・一括変更・マイルストーン/タグの選択肢に使う。
  const loadedIssues = (() => {
    const byNumber = new Map<number, ProjectIssue>();
    for (const tab of Object.values(tabs)) {
      for (const i of tab.issues) byNumber.set(i.number, i);
    }
    for (const i of orphans)
      if (!byNumber.has(i.number)) byNumber.set(i.number, i);
    return [...byNumber.values()];
  })();
  const options = buildFilterOptions(counts, orphans.length, showDone);
  // サーバーが並べ替えた順をそのまま使う（取得済み分だけ並べ替えると追加分と順序が崩れる）。
  const statusRows =
    activeKey === null
      ? filterIssues(orphans, filter, showDone, sort)
      : (activeTab?.issues ?? []);
  const metaOptions = buildMetaFilterOptions(
    loadedIssues,
    statusRows,
    openMilestones,
  );
  // 一覧から消えたマイルストーン/タグ（クローズ・ラベル削除等）の選択は無視する。
  const selMilestones = metaMilestones.filter((m) =>
    metaOptions.milestones.some((o) => o.value === m),
  );
  const selTags = metaTags.filter((t) =>
    metaOptions.tags.some((o) => o.value === t),
  );
  const metaSelected = selMilestones.length + selTags.length > 0;
  const rows = filterByMeta(statusRows, selMilestones, selTags, metaMode);
  // 「todoにする」を出す行があるときだけ、PC幅の操作列を広げる（issue #357）。
  actionsMinRef.current = rows.some(canMarkTodo) ? MARK_TODO_ACTIONS_WIDTH : 0;
  const listColumns = withMinActionsWidth(columns, actionsMinRef.current);
  const toggleMilestone = (m: string) => {
    setMetaNotice(null);
    if (selMilestones.includes(m)) {
      setMetaMilestones(selMilestones.filter((x) => x !== m));
    } else if (metaMode === "and" && selMilestones.length > 0) {
      // issueのマイルストーンは1つなので、ANDでは1つだけ選べる（入れ替える）。
      setMetaMilestones([m]);
      setMetaNotice(
        `ANDではマイルストーンは1つだけ選べます。「${selMilestones[selMilestones.length - 1]}」から「${m}」に切り替えました。`,
      );
    } else {
      setMetaMilestones([...selMilestones, m]);
    }
  };
  const toggleTag = (t: string) => {
    setMetaNotice(null);
    setMetaTags(
      selTags.includes(t) ? selTags.filter((x) => x !== t) : [...selTags, t],
    );
  };
  const changeMetaMode = (mode: MatchMode) => {
    if (selMilestones.length + selTags.length < 2 || mode === metaMode) return;
    setMetaNotice(null);
    if (mode === "and" && selMilestones.length > 1) {
      const keep = selMilestones[selMilestones.length - 1];
      setMetaMilestones([keep]);
      showToast(
        `issueのマイルストーンは1つのため、ANDでは「${keep}」の1つに絞りました。`,
      );
    }
    setMetaMode(mode);
  };
  const clearMeta = () => {
    setMetaMilestones([]);
    setMetaTags([]);
    setMetaNotice(null);
  };
  // 再取得でクローズ等により一覧から消えたissueは選択から外す。
  const selectedNums = pruneSelection(
    selected,
    loadedIssues.map((i) => i.number),
  );
  const visibleNums = rows.map((i) => i.number);
  const allState = selectAllState(visibleNums, selectedNums);
  const selectedIssues = loadedIssues.filter((i) => selectedNums.has(i.number));
  // 失敗ジョブが残っているissueの失敗印は、選択解除では消さない（issue #364）。
  const hasJob = (n: number) => findIssueJob(jobs, repo, n) !== undefined;
  const clearableFails = Object.keys(failMap).some((n) => !hasJob(Number(n)));
  const clearSelection = () => {
    setSelected(new Set());
    setFailMap((prev) => filterIssueFails(prev, hasJob));
  };

  // `j` / `k`の移動順: inbox項目（展開中のみ）→ issue一覧の行（issue #339）。
  const showInbox = load !== "error";
  const order = cursorOrder(
    sortInbox(inbox).map((it) => it.number),
    visibleNums,
    showInbox && inboxOpen,
  );

  // 再取得・絞り込み・inboxの折りたたみでカーソル行が表示から消えたら、近い行へ寄せる
  // （無ければ未選択に戻す）。
  const orderKey = order.join(",");
  useEffect(() => {
    const next = orderKey ? orderKey.split(",").map(Number) : [];
    // 更新関数は次の描画時に遅れて呼ばれるため、その時点では`prevOrderRef`が`next`に
    // 上書き済みになる。直前の並びはここで取り出して渡す。
    const prev = prevOrderRef.current;
    setCursorNum((c) => relocateCursor(c, prev, next));
    prevOrderRef.current = next;
  }, [orderKey]);

  /**
   * タグなしissueに`status:todo`を付与する（issue #357）。ラベル変更のみ。成功後は一覧を
   * 再取得して状態バッジを更新し、失敗時は一括変更と同じ行の失敗表示＋Toastで通知する。
   */
  const closeMarkTodo = useCallback(() => setMarkTodoTarget(null), []);

  const runMarkTodo = async (issueNumber: number) => {
    const label = `${shortRepoName(repo)} #${issueNumber}`;
    setMarkTodoTarget(null);
    // 同じissueに実行中・失敗中の操作がある間は重ねて実行しない（失敗印も上書きしない）。
    if (hasJob(issueNumber)) {
      showToast(
        `${label} に実行中または失敗した操作があるため、変更を開始できません。`,
        false,
        true,
      );
      return;
    }
    setMarkTodoBusy((prev) => new Set(prev).add(issueNumber));
    setFailMap((prev) => {
      if (!(issueNumber in prev)) return prev;
      const next = { ...prev };
      delete next[issueNumber];
      return next;
    });
    try {
      await postMarkTodo(repo, issueNumber);
      showToast(`${label} に status:todo を付与しました`);
      await fetchIssues("manual");
    } catch (e) {
      const message = e instanceof Error ? e.message : "不明なエラー";
      const readOnly = e instanceof HttpError && e.status === 403;
      setFailMap((prev) => ({
        ...prev,
        [issueNumber]: readOnly
          ? "読み取り専用モードのため、status:todo を付与できませんでした"
          : `status:todo を付与できませんでした（${message}）`,
      }));
      showToast(
        `${readOnly ? "読み取り専用モードのため、" : ""}${label} を todo に変更できませんでした。`,
        false,
        true,
      );
    } finally {
      setMarkTodoBusy((prev) => {
        const next = new Set(prev);
        next.delete(issueNumber);
        return next;
      });
    }
  };

  // ショートカットガイドの`Enter`: カーソル行で効くときは強調、効かない行では薄くする。
  const enterHint: EnterHint =
    cursorNum === null || !order.includes(cursorNum)
      ? "idle"
      : visibleNums.includes(cursorNum)
        ? replyLoading.has(cursorNum)
          ? "off"
          : "on"
        : plannable.includes(cursorNum)
          ? "on"
          : "off";

  // カーソル行が画面外なら見える位置までスクロールする。inboxの行も対象にするため、
  // ページ全体から探す（issue #339）。
  useEffect(() => {
    if (cursorNum === null) return;
    visibleCursorElement(cursorNum)?.scrollIntoView({ block: "nearest" });
  }, [cursorNum]);

  useIssueListShortcuts((action: IssueListAction) => {
    switch (action) {
      case "prevProject":
      case "nextProject": {
        const i = repos.indexOf(repo);
        const next = stepIndex(
          i,
          action === "nextProject" ? 1 : -1,
          repos.length,
        );
        if (next === null || next === i) return false;
        router.push(`/projects/${repos[next]}`);
        return true;
      }
      case "prevFilter":
      case "nextFilter": {
        const i = options.findIndex((o) => o.key === filter);
        const next = stepIndex(
          i,
          action === "nextFilter" ? 1 : -1,
          options.length,
        );
        if (next === null || next === i) return false;
        setFilter(options[next].key);
        setCursorNum(null);
        return true;
      }
      case "cursorDown":
      case "cursorUp": {
        const i = cursorNum === null ? -1 : order.indexOf(cursorNum);
        const next = stepIndex(
          i,
          action === "cursorDown" ? 1 : -1,
          order.length,
        );
        if (next === null) return false;
        setCursorNum(order[next]);
        return true;
      }
      case "activate": {
        // カーソル行の主な操作（issueの行は「返信する」、inbox項目は「計画する」）を押す。
        // 押せるボタンには`data-shortcut-enter`が付いており、表示条件・disabledの判定は
        // ボタン側に任せる（引用の取得中・計画の依頼中・編集中は押さない、issue #339）。
        if (cursorNum === null || !order.includes(cursorNum)) return false;
        const btn = visibleCursorElement(
          cursorNum,
        )?.querySelector<HTMLButtonElement>(
          "button[data-shortcut-enter]:not(:disabled)",
        );
        if (!btn) return false;
        btn.click();
        return true;
      }
      case "toggleSelect":
        if (cursorNum === null || !visibleNums.includes(cursorNum))
          return false;
        setSelected(toggleSelected(selectedNums, cursorNum));
        return true;
      case "clearSelection":
        // 個別編集ポップオーバー等が開いている間はフック側で無視され、そちらが閉じる。
        if (editingNum !== null) return false;
        if (selectedNums.size === 0 && !clearableFails) {
          return false;
        }
        clearSelection();
        return true;
    }
  }, composerOpen);

  /**
   * マイルストーン・ラベルの変更をバックグラウンドジョブとして投入する（issue #305 / #364）。
   * 対象に実行中・失敗中の操作があるissueが含まれる場合は開始せず、通知してfalseを返す。
   */
  const applyMeta = (nums: number[], draft: MetaDraft): boolean => {
    const accepted = startJob(
      buildMetaJobSpec({
        repo,
        numbers: nums,
        draft,
        patch: patchIssuesMeta,
        updateFails: updateIssueFails,
      }),
    );
    if (!accepted) {
      const busy = busyIssueNumbers(jobs, repo, nums);
      showToast(
        `${busy.map((n) => `#${n}`).join(", ")} に実行中または失敗した操作があるため、変更を開始できません。`,
        false,
        true,
      );
    }
    return accepted;
  };
  // 開始できたら対象を選択から外し、すぐ次の操作に戻れるようにする。
  const applyBulk = (draft: MetaDraft) => {
    if (applyMeta([...selectedNums], draft)) setSelected(new Set());
  };
  const applyOne = (issueNumber: number, draft: MetaDraft) => {
    if (applyMeta([issueNumber], draft)) setEditingNum(null);
  };
  const activeLabel = options.find((o) => o.key === filter)?.label ?? "";
  const doneCount = counts?.["status:closed"] ?? 0;
  const hiddenDone =
    filter === FILTER_ALL && !showDone && doneCount > 0
      ? ` · 完了 ${doneCount} 件は非表示`
      : "";
  const metaText =
    [...selMilestones, ...selTags].map((v) => `「${v}」`).join("") +
    (selMilestones.length + selTags.length > 1
      ? metaMode === "and"
        ? "のすべて"
        : "のいずれか"
      : "");
  const doneSwitchLive = filter === FILTER_ALL;

  const statusByRepo = new Map(state.project_status.map((p) => [p.repo, p]));
  const openCountOf = (r: string) => {
    const counts = statusByRepo.get(r)?.counts;
    return counts ? Object.values(counts).reduce((a, b) => a + b, 0) : 0;
  };

  // プロジェクトにinbox以外のissueが1件も無い（全件数が0）。件数が未取得の間は判定しない。
  const emptyProject = counts !== null && (counts.all ?? 0) === 0;
  // 「さらに読み込む」（issue #352、デザイン feature/issue-352-load-more）。
  const fetchedCount = statusRows.length;
  const totalCount =
    activeStatus !== null
      ? Math.max(counts?.[activeStatus] ?? fetchedCount, fetchedCount)
      : fetchedCount;
  const hasMore = activeTab?.hasMore ?? false;
  const more = activeKey ? moreState[activeKey] : undefined;
  const moreLoading = more === "loading";
  const restCount = Math.max(totalCount - fetchedCount, 0);
  const footer = issueFooterText({
    shown: rows.length,
    fetched: fetchedCount,
    total: totalCount,
    hasMore,
    metaSelected,
    hiddenDone,
  });
  const loadMoreBlock = hasMore && (
    <div className={styles.loadMore}>
      <button
        type="button"
        className={`${styles.loadMoreBtn} ${more === "error" ? styles.loadMoreBtnFailed : ""}`}
        onClick={loadMore}
        disabled={moreLoading}
        aria-busy={moreLoading}
        aria-label={`さらに読み込む（残り ${restCount} 件、最大${ISSUE_PAGE_SIZE}件を追加）`}
      >
        {moreLoading ? (
          <>
            <svg
              width="15"
              height="15"
              viewBox="0 0 42 42"
              aria-hidden="true"
              className={styles.loadMoreSpin}
            >
              <circle
                cx="21"
                cy="21"
                r="17"
                fill="none"
                stroke="currentColor"
                strokeWidth="5"
                opacity=".26"
              />
              <circle
                cx="21"
                cy="21"
                r="17"
                fill="none"
                stroke="currentColor"
                strokeWidth="5"
                strokeLinecap="round"
                strokeDasharray="34 200"
              />
            </svg>
            <span>読み込み中…</span>
          </>
        ) : (
          <>
            <svg
              width="14"
              height="14"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.3"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
              style={{ flex: "none" }}
            >
              <path d="M12 5v14M6 13l6 6 6-6" />
            </svg>
            <span>さらに読み込む</span>
            <span className={styles.loadMoreRest}>（残り {restCount} 件）</span>
          </>
        )}
      </button>
      {more === "error" && (
        <div role="alert" className={styles.loadMoreErr}>
          <svg
            width="14"
            height="14"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2.2"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
            style={{ flex: "none", marginTop: 2 }}
          >
            <circle cx="12" cy="12" r="9" />
            <path d="M12 8v4M12 16h.01" />
          </svg>
          <span>
            追加のissueを取得できませんでした。もう一度お試しください。
          </span>
        </div>
      )}
    </div>
  );

  const selectAllLabel =
    allState === "all"
      ? "表示中のissueの選択をすべて解除"
      : `表示中のissue（${visibleNums.length}件）をすべて選択`;
  const metaCell = (issue: ProjectIssue, job: Job | undefined) => (
    <IssueMetaCell
      jobStatus={job?.status}
      repo={repo}
      issue={issue}
      milestones={openMilestones}
      labels={repoLabels}
      selectedMilestones={selMilestones}
      selectedTags={selTags}
      open={editingNum === issue.number && !job}
      onOpen={() => setEditingNum(issue.number)}
      onClose={() => setEditingNum(null)}
      onApply={(draft) => applyOne(issue.number, draft)}
    />
  );

  return (
    <div className={styles.page}>
      <div className={styles.projectPanel}>
        <div className={styles.projectHeader}>
          <span className={styles.projectLabel}>プロジェクト</span>
        </div>
        <div
          className={styles.tabs}
          role="tablist"
          aria-label="プロジェクト"
          aria-keyshortcuts={ariaKeyShortcuts("prevProject", "nextProject")}
        >
          {repos.map((r) => {
            const selected = r === repo;
            const dotColorVar = projectDotColorVar(
              statusByRepo.get(r)?.label ?? "status:todo",
            );
            return (
              <div
                key={r}
                className={`${styles.tab} ${selected ? styles.tabSelected : ""}`}
              >
                <Link
                  href={`/projects/${r}`}
                  role="tab"
                  aria-selected={selected}
                  className={styles.tabLink}
                  title={r}
                >
                  <span
                    className={styles.tabDot}
                    style={{ background: `var(${dotColorVar})` }}
                  />
                  <span className={styles.tabName}>{shortRepoName(r)}</span>
                  {statusByRepo.get(r)?.is_orphaned && (
                    <span
                      className={styles.tabOrphan}
                      title="作業中ラベルですが処理が停止している可能性があります"
                    >
                      <WarningIcon size={12} />
                    </span>
                  )}
                  <span className={styles.tabCount} title="未完了のissue">
                    {openCountOf(r)}
                  </span>
                </Link>
                <button
                  type="button"
                  className={styles.tabIconButton}
                  title="このプロジェクトに新規タスクを作成"
                  aria-label={`${r} に新規タスクを作成`}
                  onClick={() => openNewTask(r)}
                >
                  <PlusIcon size={14} strokeWidth={2.4} />
                </button>
                <a
                  className={styles.tabIconButton}
                  href={`https://github.com/${r}/issues`}
                  target="_blank"
                  rel="noreferrer"
                  onClick={blurAfterPointerClick}
                  onAuxClick={blurAfterPointerClick}
                  title="GitHubで開く"
                  aria-label={`${r} をGitHubで開く`}
                >
                  <ExternalLinkIcon size={13} />
                </a>
              </div>
            );
          })}
        </div>
      </div>

      {/* 状態タブの取得中も消さない（プロジェクト単位の取得結果から出す）。 */}
      {load === "ready" && orphans.length > 0 && (
        <div className={styles.orphanBanner}>
          <span className={styles.orphanBannerIcon}>
            <WarningIcon size={16} />
          </span>
          <div className={styles.orphanBannerText}>
            <div className={styles.orphanBannerTitle}>
              停止している可能性があるissueが {orphans.length} 件
            </div>
            <div className={styles.orphanBannerBody}>
              「作業中」ラベルのまま、エージェントの処理が一定時間進んでいません。内容を確認し、返信で再開や中止を指示してください。
            </div>
          </div>
          <button
            type="button"
            className={styles.orphanBannerBtn}
            onClick={() =>
              setFilter((f) =>
                f === FILTER_ORPHAN ? FILTER_ALL : FILTER_ORPHAN,
              )
            }
          >
            {filter === FILTER_ORPHAN ? "すべて表示に戻す" : "該当のみ表示"}
          </button>
        </div>
      )}

      {showInbox && (
        <InboxSection
          repo={repo}
          items={inbox}
          onChanged={() => void fetchIssues("poll")}
          open={inboxOpen}
          onOpenChange={setInboxOpen}
          cursorNum={cursorNum}
          onPlannableChange={setPlannable}
        />
      )}

      <div
        className={styles.listPanel}
        ref={listPanelRef}
        style={
          {
            "--issue-cols": columnsToTemplate(listColumns),
          } as React.CSSProperties
        }
      >
        <div className={styles.toolbar}>
          <div
            className={styles.filterRow}
            role="group"
            aria-label="状態で絞り込み"
          >
            {options.map((o) => {
              const active = filter === o.key;
              const isOrphan = o.key === FILTER_ORPHAN;
              const dotMeta =
                o.key === FILTER_ALL || isOrphan
                  ? null
                  : statusCountMeta(o.key);
              return (
                <button
                  key={o.key}
                  type="button"
                  aria-pressed={active}
                  aria-keyshortcuts={ariaKeyShortcuts(
                    "prevFilter",
                    "nextFilter",
                  )}
                  className={`${styles.filterBtn} ${active ? styles.filterBtnActive : ""} ${isOrphan ? styles.filterBtnOrphan : ""}`}
                  style={
                    o.count === 0 && !active ? { opacity: 0.55 } : undefined
                  }
                  onClick={() => setFilter(o.key)}
                >
                  {isOrphan && <WarningIcon size={12} />}
                  {dotMeta && (
                    <span
                      className={styles.filterDot}
                      style={{ background: `var(${dotMeta.colorVar})` }}
                    />
                  )}
                  {o.label}
                  <span className={styles.filterCount}>{o.count}</span>
                </button>
              );
            })}
          </div>
          <div className={styles.toolbarRight}>
            <button
              type="button"
              role="switch"
              aria-checked={showDone}
              className={styles.doneSwitch}
              style={{ opacity: doneSwitchLive ? 1 : 0.5 }}
              title={
                doneSwitchLive
                  ? "完了したissueも一覧に含める"
                  : "「すべて」表示時に有効"
              }
              onClick={() => setShowDone((v) => !v)}
            >
              <span
                className={styles.doneTrack}
                style={{
                  background: showDone
                    ? "var(--accent-blue)"
                    : "var(--border-subtle)",
                }}
              >
                <span
                  className={styles.doneKnob}
                  style={{
                    transform: showDone ? "translateX(12px)" : "none",
                  }}
                />
              </span>
              完了を表示
            </button>
            <label className={styles.sortLabel}>
              <svg
                width="14"
                height="14"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
                style={{ flex: "none" }}
                aria-hidden="true"
              >
                <path d="M7 4v16M3 16l4 4 4-4M17 20V4M13 8l4-4 4 4" />
              </svg>
              <select
                className={styles.sortSelect}
                value={sort}
                aria-label="並び替え"
                onChange={(e) => setSort(e.target.value as "desc" | "asc")}
              >
                <option value="desc">更新が新しい順</option>
                <option value="asc">更新が古い順</option>
              </select>
            </label>
            <SyncAgo
              className={styles.sync}
              fetchedAt={statusByRepo.get(repo)?.fetched_at ?? null}
              loadingText={refreshing ? "取得中…" : undefined}
            />
            <RefreshButton
              size="md"
              refreshing={refreshing || load === "loading"}
              title="issueを再取得"
              onClick={() => fetchIssues("manual")}
            />
          </div>
        </div>

        {load === "ready" && (
          <MetaFilter
            milestones={metaOptions.milestones}
            tags={metaOptions.tags}
            selectedMilestones={selMilestones}
            selectedTags={selTags}
            mode={metaMode}
            notice={metaNotice}
            onToggleMilestone={toggleMilestone}
            onToggleTag={toggleTag}
            onClearMilestones={() => {
              setMetaMilestones([]);
              setMetaNotice(null);
            }}
            onClearTags={() => setMetaTags([])}
            onModeChange={changeMetaMode}
            onClear={clearMeta}
            onCloseDropdown={() => setMetaNotice(null)}
          />
        )}

        {listLoading && (
          <div className={styles.loading}>
            <div className={styles.loadingHead}>
              <svg
                width="15"
                height="15"
                viewBox="0 0 42 42"
                className={styles.spinner}
                aria-hidden="true"
              >
                <circle
                  cx="21"
                  cy="21"
                  r="17"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="5"
                  opacity=".26"
                />
                <circle
                  cx="21"
                  cy="21"
                  r="17"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="5"
                  strokeLinecap="round"
                  strokeDasharray="34 200"
                  className={styles.spinnerArc}
                />
              </svg>
              {repo} のissueを読み込み中…
            </div>
            {SKELETON_WIDTHS.map((w) => (
              <div key={w} className={styles.skeletonRow}>
                <span className={styles.skeletonNum} />
                <span
                  className={styles.skeletonTitle}
                  style={{ width: `${w}%` }}
                />
                <span className={styles.skeletonSpacer} />
                <span className={styles.skeletonBadge} />
                <span className={styles.skeletonTime} />
              </div>
            ))}
          </div>
        )}

        {listError && (
          <div className={styles.empty}>
            <div className={`${styles.emptyIcon} ${styles.emptyIconWarn}`}>
              <svg
                width="26"
                height="26"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2.3"
                strokeLinecap="round"
                strokeLinejoin="round"
                aria-hidden="true"
              >
                <circle cx="12" cy="12" r="9" />
                <path d="M12 7v6M12 16.5v.01" />
              </svg>
            </div>
            <div>
              <div className={styles.emptyTitle}>
                issueを取得できませんでした
              </div>
              <div className={styles.emptyBody}>
                {errorMessage}
                。時間をおいて再試行するか、GitHubで直接確認してください。
              </div>
            </div>
            <div className={styles.emptyActions}>
              <button
                type="button"
                className={styles.primaryBtn}
                onClick={() =>
                  load === "error" || !activeStatus
                    ? fetchIssues("initial")
                    : loadTab(activeStatus, sort)
                }
              >
                <svg
                  width="15"
                  height="15"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  style={{ flex: "none" }}
                  aria-hidden="true"
                >
                  <path d="M21 12a9 9 0 1 1-2.6-6.4" />
                  <path d="M21 4v5h-5" />
                </svg>
                再試行
              </button>
              <a
                className={styles.ghostBtn}
                href={`https://github.com/${repo}/issues`}
                target="_blank"
                rel="noreferrer"
              >
                GitHubで開く
                <ExternalLinkIcon size={12} />
              </a>
            </div>
          </div>
        )}

        {ready && emptyProject && (
          <div className={styles.empty}>
            <div className={styles.emptyIcon}>
              <svg
                width="26"
                height="26"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.9"
                strokeLinecap="round"
                strokeLinejoin="round"
                aria-hidden="true"
              >
                <path d="M22 12h-6l-2 3h-4l-2-3H2" />
                <path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11Z" />
              </svg>
            </div>
            <div>
              <div className={styles.emptyTitle}>issueはまだありません</div>
              <div className={styles.emptyBody}>
                {repo} でタスクを作成すると、ここに一覧表示されます。
              </div>
            </div>
            <button
              type="button"
              className={styles.primaryBtn}
              onClick={() => openNewTask(repo)}
            >
              <svg
                width="15"
                height="15"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2.4"
                strokeLinecap="round"
                strokeLinejoin="round"
                style={{ flex: "none" }}
                aria-hidden="true"
              >
                <path d="M12 5v14M5 12h14" />
              </svg>
              新規タスクを作成
            </button>
          </div>
        )}

        {ready && !emptyProject && rows.length === 0 && (
          <div className={`${styles.empty} ${styles.emptyCompact}`}>
            <div className={styles.noMatchTitle}>
              この条件に一致するissueはありません
            </div>
            <div className={styles.noMatchBody}>
              {metaSelected
                ? `${filter === FILTER_ALL ? "" : `状態「${activeLabel}」で、`}${metaText}に一致するissueは現在0件です。`
                : `「${activeLabel}」のissueは現在0件です。`}
            </div>
            <button
              type="button"
              className={styles.ghostBtn}
              onClick={() => {
                setFilter(FILTER_ALL);
                clearMeta();
              }}
            >
              絞り込みを解除
            </button>
          </div>
        )}
        {/* 取得済みの分に一致するissueが無くても、続きを読み込めるようにする（デザインの
            lm.showは絞り込みで0件の場合も表示する）。 */}
        {ready && !emptyProject && rows.length === 0 && loadMoreBlock}

        {ready && rows.length > 0 && (
          <>
            {selectedNums.size > 0 && (
              <BulkBar
                repo={repo}
                selected={selectedIssues}
                milestones={openMilestones}
                labels={repoLabels}
                onApply={applyBulk}
                onClear={clearSelection}
              />
            )}
            <div
              className={`${styles.head} ${selectedNums.size > 0 ? styles.headWithBar : ""}`}
            >
              <label className={styles.cbLabel}>
                <input
                  type="checkbox"
                  className={styles.cb}
                  checked={allState === "all"}
                  ref={(el) => {
                    if (el) el.indeterminate = allState === "some";
                  }}
                  onChange={() =>
                    setSelected(toggleSelectAll(visibleNums, selectedNums))
                  }
                  aria-label={selectAllLabel}
                  title={selectAllLabel}
                />
              </label>
              <span className={styles.headCell}>
                #{columnHandle("number", "right")}
              </span>
              <span>タイトル</span>
              <span className={styles.headCell}>
                状態{columnHandle("status", "left")}
              </span>
              <span className={`${styles.headCell} ${styles.headIcon}`}>
                <CommentIcon size={12} />
                {columnHandle("comments", "left")}
              </span>
              <span className={styles.headCell}>
                更新{columnHandle("updated", "left")}
              </span>
              <span className={styles.headCell}>
                {columnHandle("actions", "left")}
              </span>
            </div>
            <div className={styles.selectAllRow}>
              <label className={styles.selectAllLabel}>
                <input
                  type="checkbox"
                  className={styles.cb}
                  checked={allState === "all"}
                  ref={(el) => {
                    if (el) el.indeterminate = allState === "some";
                  }}
                  onChange={() =>
                    setSelected(toggleSelectAll(visibleNums, selectedNums))
                  }
                  aria-label={selectAllLabel}
                />
                {allState === "some"
                  ? `${visibleNums.filter((n) => selectedNums.has(n)).length}/${visibleNums.length}件を選択中`
                  : allState === "all"
                    ? "すべて選択中"
                    : "すべて選択"}
              </label>
              <span className={styles.selectAllCount}>
                {visibleNums.length}件
              </span>
            </div>
            <div className={styles.rows}>
              {rows.map((issue) => {
                const done = isClosed(issue);
                const url = `https://github.com/${repo}/issues/${issue.number}`;
                const ago = formatRelativeTime(issue.updated_at);
                const absTime = `${formatAbsoluteTime(issue.updated_at)} に更新`;
                const picked = selectedNums.has(issue.number);
                const isCursor = cursorNum === issue.number;
                const job = findIssueJob(jobs, repo, issue.number);
                const metaJob = job?.kind === "meta" ? job : undefined;
                const failReason = failMap[issue.number];
                const failMsg =
                  failReason &&
                  failMarkText(failReason, metaJob?.status === "error");
                const rowClass = [
                  styles.row,
                  done ? styles.rowDone : "",
                  issue.is_orphaned ? styles.rowOrphan : "",
                  picked ? styles.rowSelected : "",
                  isCursor ? styles.rowCursor : "",
                  editingNum === issue.number ? styles.rowEditing : "",
                ].join(" ");
                const cardClass = [
                  styles.card,
                  done ? styles.cardDone : "",
                  issue.is_orphaned ? styles.cardOrphan : "",
                  picked ? styles.cardSelected : "",
                  isCursor ? styles.cardCursor : "",
                  failMsg ? styles.cardFailed : "",
                  editingNum === issue.number ? styles.rowEditing : "",
                ].join(" ");
                const checkbox = (
                  <label className={styles.cbLabel}>
                    <input
                      type="checkbox"
                      className={styles.cb}
                      checked={picked}
                      onChange={() =>
                        setSelected(toggleSelected(selectedNums, issue.number))
                      }
                      aria-label={`#${issue.number} を選択`}
                    />
                  </label>
                );
                const failMark = failMsg && (
                  <span
                    className={styles.failMark}
                    role="img"
                    aria-label={`#${issue.number} の更新に失敗: ${failMsg}`}
                    title={`#${issue.number} の更新に失敗: ${failMsg}`}
                  >
                    <WarnTriangle size={12} />
                  </span>
                );
                const reply = () =>
                  openReplyWithQuote(issue.number, issue.title);
                const replyBusy = replyLoading.has(issue.number);
                const markTodo = canMarkTodo(issue) && (
                  <MarkTodoButton
                    busy={markTodoBusy.has(issue.number)}
                    onClick={() =>
                      setMarkTodoTarget({
                        number: issue.number,
                        title: issue.title,
                      })
                    }
                  />
                );
                return (
                  <div key={issue.number} className={styles.item}>
                    <DispatchDiagnosisSlot
                      repo={repo}
                      number={issue.number}
                      title={issue.title}
                      busy={job !== undefined}
                    >
                      {({ iconTrigger, panel }) => (
                        <>
                          <div
                            className={rowClass}
                            data-cursor-target={issue.number}
                            aria-current={isCursor ? "true" : undefined}
                          >
                            {checkbox}
                            <span className={styles.numCell}>
                              <span className={styles.num}>
                                #{issue.number}
                              </span>
                              {failMark}
                            </span>
                            <div className={styles.titleCell}>
                              <a
                                className={`${styles.title} ${done ? styles.titleDone : ""}`}
                                href={url}
                                target="_blank"
                                rel="noreferrer"
                                onClick={blurAfterPointerClick}
                                onAuxClick={blurAfterPointerClick}
                                title={issue.title}
                              >
                                {issue.title}
                              </a>
                              {metaCell(issue, metaJob)}
                              {issue.is_orphaned && (
                                <span className={styles.orphanNote}>
                                  <WarningIcon size={12} />
                                  停止の可能性 · {orphanNote(issue.updated_at)}
                                </span>
                              )}
                            </div>
                            <div className={styles.badgeCell}>
                              <StatusBadge issue={issue} />
                            </div>
                            <span className={styles.num}>
                              {issue.comments_count}
                            </span>
                            <span className={styles.ago} title={absTime}>
                              {ago}
                            </span>
                            <div className={styles.replyCell}>
                              {!done && iconTrigger(14)}
                              {markTodo}
                              <button
                                type="button"
                                className={`${styles.replyBtn} ${styles.enterHost}`}
                                onClick={reply}
                                disabled={replyBusy}
                                data-shortcut-enter=""
                                aria-keyshortcuts={
                                  isCursor ? "Enter" : undefined
                                }
                              >
                                <ReplyIcon size={13} />
                                返信する
                                {isCursor && <EnterKbd />}
                              </button>
                            </div>
                          </div>
                          <div
                            className={cardClass}
                            data-cursor-target={issue.number}
                            aria-current={isCursor ? "true" : undefined}
                          >
                            <div className={styles.cardTop}>
                              {checkbox}
                              {failMark}
                              <StatusBadge issue={issue} />
                              {issue.is_orphaned && (
                                <span className={styles.orphanNoteInline}>
                                  <WarningIcon size={12} />
                                  停止の可能性
                                </span>
                              )}
                              <span className={styles.cardSpacer} />
                              <span className={styles.num}>
                                #{issue.number}
                              </span>
                            </div>
                            <a
                              className={`${styles.title} ${styles.titleCard} ${done ? styles.titleDone : ""}`}
                              href={url}
                              target="_blank"
                              rel="noreferrer"
                              onClick={blurAfterPointerClick}
                              onAuxClick={blurAfterPointerClick}
                            >
                              {issue.title}
                            </a>
                            {metaCell(issue, metaJob)}
                            <div className={styles.cardMeta}>
                              <span className={styles.metaItem} title={absTime}>
                                <svg
                                  width="13"
                                  height="13"
                                  viewBox="0 0 24 24"
                                  fill="none"
                                  stroke="currentColor"
                                  strokeWidth="2.1"
                                  strokeLinecap="round"
                                  strokeLinejoin="round"
                                  style={{ flex: "none" }}
                                  aria-hidden="true"
                                >
                                  <circle cx="12" cy="12" r="9" />
                                  <path d="M12 7v5l3 2" />
                                </svg>
                                {ago}
                              </span>
                              <span
                                className={`${styles.metaItem} ${styles.num}`}
                              >
                                <CommentIcon size={13} />
                                {issue.comments_count}
                              </span>
                              <div className={styles.cardActions}>
                                {!done && iconTrigger(15)}
                                {markTodo}
                                <button
                                  type="button"
                                  className={`${styles.replyBtn} ${styles.enterHost}`}
                                  onClick={reply}
                                  disabled={replyBusy}
                                  data-shortcut-enter=""
                                  aria-keyshortcuts={
                                    isCursor ? "Enter" : undefined
                                  }
                                >
                                  <ReplyIcon size={14} />
                                  返信する
                                  {isCursor && <EnterKbd />}
                                </button>
                              </div>
                            </div>
                          </div>
                          {/* メタ変更はセルのチップとヘッダーの処理状況で示す。 */}
                          {job && job.kind !== "meta" && (
                            <JobStatus
                              job={job}
                              onRetry={() => retryJob(job.key)}
                              onDismiss={() => dismissJob(job.key)}
                            />
                          )}
                          {!done && panel && (
                            <div className={diagStyles.panelWrap}>{panel}</div>
                          )}
                        </>
                      )}
                    </DispatchDiagnosisSlot>
                  </div>
                );
              })}
            </div>
            {loadMoreBlock}
            <div className={styles.foot}>
              <span>{footer.text}</span>
              {footer.note && (
                <span className={styles.footNote}>{footer.note}</span>
              )}
            </div>
          </>
        )}
      </div>

      {markTodoTarget && (
        <MarkTodoDialog
          label={`${shortRepoName(repo)} #${markTodoTarget.number}`}
          title={markTodoTarget.title}
          onOk={() => void runMarkTodo(markTodoTarget.number)}
          onCancel={closeMarkTodo}
        />
      )}

      <ShortcutGuide
        hasSelection={selectedNums.size > 0}
        enterHint={enterHint}
      />
    </div>
  );
}
