"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { fetchProjects, fetchSettings, fetchState } from "@/lib/api";
import {
  DEFAULT_DASHBOARD_SETTINGS,
  type DashboardSettings,
} from "@/lib/settings";
import {
  EMPTY_STATUS_COUNTS,
  type AggregatedState,
  type InboxItem,
  type IssueComment,
  type ProjectExecutionSettings,
} from "@/lib/types";
import {
  invalidateIssueCache,
  lookupIssueCache,
  storeIssueCache,
  storeIssueTab,
  type IssueCacheEntry,
  type IssueTabCache,
} from "@/lib/issueCache";
import type { IssueCounts } from "@/lib/types";
import { AppProvider } from "./AppContext";
import Header from "./Header";
import Sidebar from "./Sidebar";
import BottomNav from "./BottomNav";
import { useJobs } from "@/lib/useJobs";
import { useGlobalShortcuts } from "@/lib/useGlobalShortcuts";
import type { IssueFails } from "@/lib/metaJob";
import ComposerBar, { type ComposerMode, type IssueRef } from "./ComposerBar";
import Toast from "./Toast";
import styles from "./AppShell.module.css";

const TOAST_DURATION_MS = 4_600;
const EMPTY_STATE: AggregatedState = {
  decisions: [],
  reviews: [],
  project_status: [],
  status_counts: EMPTY_STATUS_COUNTS,
  last_polled_at: null,
};

/**
 * 全画面共通のレイアウト（ヘッダー・サイドバー／ボトムナビ・指示入力欄・トースト）と、
 * 画面間で共有するポーリング状態を持つ（issue #116）。指示入力欄とトーストは
 * Claude Designに合わせ、サイドバー・ボトムナビを除いたコンテンツ領域に重ねて配置する。
 */
export default function AppShell({ children }: { children: React.ReactNode }) {
  useGlobalShortcuts();
  const [state, setState] = useState<AggregatedState>(EMPTY_STATE);
  const [repos, setRepos] = useState<string[]>([]);
  const [projectSettings, setProjectSettings] = useState<
    Record<string, ProjectExecutionSettings>
  >({});
  const [error, setError] = useState<string | null>(null);
  const [settings, setSettings] = useState<DashboardSettings>(
    DEFAULT_DASHBOARD_SETTINGS,
  );

  const [composerOpen, setComposerOpen] = useState(false);
  const [composerMode, setComposerMode] = useState<ComposerMode>("new");
  const [replyTarget, setReplyTarget] = useState<IssueRef | null>(null);
  const [newTaskRepo, setNewTaskRepo] = useState("");
  // 「計画する」の入力元になったinbox項目（issue #288）。承認すると新規作成ではなく昇格する。
  const [newTaskInbox, setNewTaskInbox] = useState<InboxItem | null>(null);

  const [toast, setToast] = useState<{
    show: boolean;
    text: string;
    error: boolean;
    warn: boolean;
    quiet: boolean;
  }>({
    show: false,
    text: "",
    error: false,
    warn: false,
    quiet: false,
  });
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const showToast = useCallback(
    (text: string, isError = false, isWarn = false, isQuiet = false) => {
      if (toastTimer.current) clearTimeout(toastTimer.current);
      setToast({
        show: true,
        text,
        error: isError,
        warn: isWarn,
        quiet: isQuiet,
      });
      toastTimer.current = setTimeout(
        () => setToast((t) => ({ ...t, show: false })),
        TOAST_DURATION_MS,
      );
    },
    [],
  );

  useEffect(() => {
    return () => {
      if (toastTimer.current) clearTimeout(toastTimer.current);
    };
  }, []);

  const refresh = useCallback((): Promise<void> => {
    return fetchState()
      .then((data) => {
        setState(data);
        setError(null);
      })
      .catch((e) => {
        setError(e instanceof Error ? e.message : "状態の取得に失敗しました");
      });
  }, []);

  // 画面遷移・タブ切替をまたいで保持するプロジェクト別issue一覧キャッシュ（issue #198）。
  const issueCache = useRef(new Map<string, IssueCacheEntry>());
  const lookupIssues = useCallback(
    (repo: string) =>
      lookupIssueCache(
        issueCache.current,
        repo,
        Date.now(),
        settings.issueCacheTtlMs,
      ),
    [settings.issueCacheTtlMs],
  );
  const storeIssues = useCallback(
    (repo: string, entry: Omit<IssueCacheEntry, "fetchedAt">) => {
      storeIssueCache(issueCache.current, repo, entry, Date.now());
    },
    [],
  );
  const storeIssuesTab = useCallback(
    (
      repo: string,
      key: string,
      tab: IssueTabCache,
      counts: IssueCounts | null,
    ) => {
      storeIssueTab(issueCache.current, repo, key, tab, counts);
    },
    [],
  );
  // 書き込み系操作の後にキャッシュを破棄したことを、表示中のissue一覧へ知らせる（issue #352）。
  const [issueCacheEpoch, setIssueCacheEpoch] = useState(0);
  // 操作元が対象リポジトリを特定できないため、全リポジトリ分を破棄する。
  const refreshAfterAction = useCallback((): Promise<void> => {
    invalidateIssueCache(issueCache.current);
    setIssueCacheEpoch((n) => n + 1);
    return refresh();
  }, [refresh]);

  const [issueFails, setIssueFails] = useState<IssueFails>({});
  const updateIssueFails = useCallback(
    (
      repo: string,
      update: (
        prev: Readonly<Record<number, string>>,
      ) => Record<number, string>,
    ) => {
      setIssueFails((all) => ({ ...all, [repo]: update(all[repo] ?? {}) }));
    },
    [],
  );

  const { jobs, startJob, retryJob, dismissJob } = useJobs({
    showToast,
    onSettled: refreshAfterAction,
  });

  const refreshProjects = useCallback((): Promise<void> => {
    // refresh()と同様、取得失敗時は前回の一覧を残す（別タブでのプロジェクト設定変更や
    // config/projects.yaml直接編集を定期反映するためのポーリング対象でもあるため、
    // 一時的な取得失敗でプロジェクト一覧・PROXY表示を消さない）。
    return fetchProjects()
      .then((data) => {
        setRepos(data.repos);
        setProjectSettings(data.settings);
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    refresh();
    refreshProjects();
    fetchSettings().then(setSettings);
  }, [refresh, refreshProjects]);

  useEffect(() => {
    const interval = setInterval(() => {
      refresh();
      refreshProjects();
    }, settings.pollIntervalMs);
    return () => clearInterval(interval);
  }, [refresh, refreshProjects, settings.pollIntervalMs]);

  const openReply = useCallback(
    (
      repo: string,
      issueNumber: number,
      title: string,
      comments?: IssueComment[],
      isIssueBody?: boolean,
    ) => {
      setComposerMode("reply");
      // 返信先コメントは返信を開いた時点のスナップショットを保持する（ポーリングで
      // commentsが更新されても入れ替えない）。
      setReplyTarget({
        repo,
        number: issueNumber,
        title,
        comments,
        isIssueBody,
        openedAt: new Date().toISOString(),
      });
      setComposerOpen(true);
    },
    [],
  );

  const [planEpoch, setPlanEpoch] = useState(0);
  const [planRequests, setPlanRequests] = useState<readonly string[]>([]);
  const markPlanRequested = useCallback((r: string, n: number) => {
    const key = `${r}#${n}`;
    setPlanRequests((prev) => (prev.includes(key) ? prev : [...prev, key]));
    setPlanEpoch((e) => e + 1);
  }, []);
  const clearPlanRequested = useCallback((r: string, n: number) => {
    const key = `${r}#${n}`;
    setPlanRequests((prev) =>
      prev.includes(key) ? prev.filter((k) => k !== key) : prev,
    );
  }, []);

  const openNewTask = useCallback((repo: string, inbox?: InboxItem) => {
    setComposerMode("new");
    setNewTaskRepo(repo);
    setNewTaskInbox(inbox ?? null);
    setComposerOpen(true);
  }, []);

  const attentionCount = state.decisions.length + state.reviews.length;
  const anyOrphan = state.project_status.some((p) => p.is_orphaned);

  return (
    <AppProvider
      value={{
        state,
        repos,
        projectSettings,
        error,
        settings,
        jobs,
        startJob,
        retryJob,
        dismissJob,
        issueFails,
        updateIssueFails,
        refresh,
        refreshProjects,
        refreshAfterAction,
        lookupIssues,
        storeIssues,
        storeIssuesTab,
        issueCacheEpoch,
        showToast,
        openReply,
        openNewTask,
        composerOpen,
        planEpoch,
        planRequests,
        markPlanRequested,
        clearPlanRequested,
      }}
    >
      <div className={styles.shell}>
        <Header />
        <div className={styles.body}>
          <Sidebar attentionCount={attentionCount} anyOrphan={anyOrphan} />
          <div className={styles.contentPane}>
            <div className={styles.screen}>{children}</div>
            <Toast
              show={toast.show}
              text={toast.text}
              error={toast.error}
              warn={toast.warn}
              quiet={toast.quiet}
            />
            <ComposerBar
              open={composerOpen}
              mode={composerMode}
              replyTarget={replyTarget}
              onClearReplyTarget={() => setReplyTarget(null)}
              onClose={() => setComposerOpen(false)}
              repos={repos}
              newTaskRepo={newTaskRepo}
              onNewTaskRepoChange={setNewTaskRepo}
              inboxTarget={newTaskInbox}
            />
          </div>
          <BottomNav attentionCount={attentionCount} anyOrphan={anyOrphan} />
        </div>
      </div>
    </AppProvider>
  );
}
