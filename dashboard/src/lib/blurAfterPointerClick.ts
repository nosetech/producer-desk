/**
 * 別タブで開くリンクをマウス等でクリックした後、リンクにフォーカスを残さない（issue #365）。
 * 残ると、issue一覧の`Enter`がショートカットではなくリンクの再実行になる
 * （`shortcuts.ts`の`ignoreOnInteractive`）。`onClick` / `onAuxClick`（中クリック）に渡す。
 * キーボード（`Enter`）による実行は`detail`が0になるため、フォーカスを保つ。
 */
export function blurAfterPointerClick(event: {
  detail: number;
  currentTarget: { blur: () => void };
}): void {
  if (event.detail > 0) event.currentTarget.blur();
}
