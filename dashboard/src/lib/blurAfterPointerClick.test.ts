import { describe, expect, it, vi } from "vitest";
import { blurAfterPointerClick } from "./blurAfterPointerClick";

describe("blurAfterPointerClick", () => {
  it("マウスのクリックではフォーカスを外す", () => {
    const blur = vi.fn();
    blurAfterPointerClick({ detail: 1, currentTarget: { blur } });
    expect(blur).toHaveBeenCalledTimes(1);
  });

  it("キーボード（Enter）での実行ではフォーカスを保つ", () => {
    const blur = vi.fn();
    blurAfterPointerClick({ detail: 0, currentTarget: { blur } });
    expect(blur).not.toHaveBeenCalled();
  });
});
