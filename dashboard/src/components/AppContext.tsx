"use client";

import { createContext, useContext } from "react";
import type {
  AggregatedState,
  InboxItem,
  IssueComment,
  ProjectExecutionSettings,
} from "@/lib/types";
import type { DashboardSettings } from "@/lib/settings";
import type {
  IssueCacheEntry,
  IssueCacheLookup,
  IssueTabCache,
} from "@/lib/issueCache";
import type { IssueCounts } from "@/lib/types";
import type { Job } from "@/lib/jobs";
import type { JobSpec } from "@/lib/useJobs";
import type { IssueFails } from "@/lib/metaJob";

export interface AppContextValue {
  state: AggregatedState;
  repos: string[];
  projectSettings: Record<string, ProjectExecutionSettings>;
  error: string | null;
  /** config/projects.yamlのタイミング系設定（issue #201）。取得前・失敗時は従来の固定値。 */
  settings: DashboardSettings;
  /** 実行中・失敗中の操作（承認・マージ・返信・新規作成・メタ変更）。issue単位で独立（issue #212）。 */
  jobs: Job[];
  startJob: (spec: JobSpec) => boolean;
  retryJob: (key: string) => void;
  dismissJob: (key: string) => void;
  /** issue一覧で更新に失敗した行のエラー。プロジェクト切替をまたいで保持する（issue #364）。 */
  issueFails: IssueFails;
  updateIssueFails: (
    repo: string,
    update: (prev: Readonly<Record<number, string>>) => Record<number, string>,
  ) => void;
  refresh: () => Promise<void>;
  refreshProjects: () => Promise<void>;
  /** 指示操作・承認・新規issue作成の成功後に呼ぶ。issue一覧キャッシュを破棄してから`refresh()`する。 */
  refreshAfterAction: () => Promise<void>;
  /** プロジェクト別issue一覧のクライアントキャッシュ（issue #198）。 */
  lookupIssues: (repo: string) => IssueCacheLookup;
  storeIssues: (
    repo: string,
    entry: Omit<IssueCacheEntry, "fetchedAt">,
  ) => void;
  /** 状態タブ1つ分のキャッシュを差し替える（タブの初回取得・「さらに読み込む」、issue #352）。 */
  storeIssuesTab: (
    repo: string,
    key: string,
    tab: IssueTabCache,
    counts: IssueCounts | null,
  ) => void;
  /** `refreshAfterAction`でキャッシュを破棄するたびに増える（表示中の一覧の再取得用、issue #352）。 */
  issueCacheEpoch: number;
  showToast: (
    text: string,
    isError?: boolean,
    isWarn?: boolean,
    /** 控えめな通知（グレー枠）。依頼の受付・計画の完了など（issue #299）。 */
    isQuiet?: boolean,
  ) => void;
  openReply: (
    repo: string,
    issueNumber: number,
    title: string,
    /** 引用候補のコメント一覧（古い→新しい順、初期表示は末尾）。 */
    comments?: IssueComment[],
    /** commentsがコメントではなくissue本文であることを示す（issue #231）。 */
    isIssueBody?: boolean,
  ) => void;
  /** 新規タスク作成を開く。inbox項目を渡すと「AIに計画してもらう」をその項目を入力元に起動する（issue #288）。 */
  openNewTask: (repo: string, inbox?: InboxItem) => void;
  /** 返信・新規作成のバー（ComposerBar）を開いているか。画面内ショートカットの`Esc`判定に使う（issue #322）。 */
  composerOpen: boolean;
  /**
   * inbox項目の計画を依頼した直後の通知（issue #315）。ComposerBarとInboxSectionは計画ジョブを
   * 別々にポーリングしているため、依頼直後にinbox側へ即時反映させる。
   * `planRequests`は依頼済みだがinbox側のジョブ一覧にまだ現れていない項目（`repo#番号`）。
   */
  planEpoch: number;
  planRequests: readonly string[];
  markPlanRequested: (repo: string, inboxNumber: number) => void;
  clearPlanRequested: (repo: string, inboxNumber: number) => void;
}

const AppContext = createContext<AppContextValue | null>(null);

export const AppProvider = AppContext.Provider;

export function useApp(): AppContextValue {
  const value = useContext(AppContext);
  if (!value) throw new Error("useApp は AppShell 配下で使用してください");
  return value;
}
