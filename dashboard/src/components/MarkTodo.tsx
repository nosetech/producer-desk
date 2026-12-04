"use client";

import { useEffect } from "react";
import styles from "./MarkTodo.module.css";

/**
 * タグなし（状態ラベル未付与）issueの行・カードに出す「todoにする」ボタン（issue #357）。
 * 実行中はスピナーと「変更中…」を表示して無効化する（同じ行の他の操作は妨げない）。
 */
export function MarkTodoButton({
  busy,
  onClick,
}: {
  busy: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      className={styles.btn}
      onClick={onClick}
      disabled={busy}
      aria-busy={busy}
      aria-haspopup="dialog"
      title={
        busy
          ? "status:todo を付与しています"
          : "status:todo を付けて、producer-desk の管理対象に戻します"
      }
    >
      {busy ? (
        <>
          <svg
            width="13"
            height="13"
            viewBox="0 0 42 42"
            aria-hidden="true"
            className={styles.spin}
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
          変更中…
        </>
      ) : (
        <>
          <span aria-hidden="true" className={styles.dot} />
          todoにする
        </>
      )}
    </button>
  );
}

/** 「todoにする」の確認ダイアログ（判断待ちカードの「レビュー待ちに変更」と同じ構成）。 */
export function MarkTodoDialog({
  label,
  title,
  onOk,
  onCancel,
}: {
  /** 例: `producer-desk #357` */
  label: string;
  title: string;
  onOk: () => void;
  onCancel: () => void;
}) {
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.stopPropagation();
        onCancel();
      }
    }
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [onCancel]);

  return (
    <div className={styles.overlay} onClick={onCancel}>
      <div
        className={styles.dialog}
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="mark-todo-title"
        aria-describedby="mark-todo-desc"
        onClick={(e) => e.stopPropagation()}
      >
        <div className={styles.headingRow}>
          <span className={styles.iconBadge}>
            <svg
              width="18"
              height="18"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.3"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <path d="M12 2H2v10l9.3 9.3a1 1 0 0 0 1.4 0l8.6-8.6a1 1 0 0 0 0-1.4Z" />
              <path d="M7 7h.01" />
            </svg>
          </span>
          <div id="mark-todo-title" className={styles.heading}>
            todoに変更しますか？
          </div>
        </div>
        <p className={styles.detail}>
          <span className={styles.detailNumber}>{label}</span> — {title}
        </p>
        <p id="mark-todo-desc" className={styles.note}>
          このissueに <code>status:todo</code>{" "}
          を付与します。AIへの指示コメントは投稿されず、ラベルのみ変更されます。
        </p>
        <div className={styles.labelDiff}>
          <span className={styles.labelFrom}>タグなし</span>
          <svg
            width="13"
            height="13"
            viewBox="0 0 24 24"
            fill="none"
            stroke="var(--text-tertiary)"
            strokeWidth="2.4"
            strokeLinecap="round"
            strokeLinejoin="round"
            style={{ flex: "none" }}
            aria-hidden="true"
          >
            <path d="M5 12h14M13 6l6 6-6 6" />
          </svg>
          <span className={styles.labelTo}>status:todo</span>
        </div>
        <div className={styles.actions}>
          <button type="button" className={styles.cancelBtn} onClick={onCancel}>
            キャンセル
          </button>
          <button
            type="button"
            className={styles.okBtn}
            onClick={onOk}
            autoFocus
          >
            todoにする
          </button>
        </div>
      </div>
    </div>
  );
}
