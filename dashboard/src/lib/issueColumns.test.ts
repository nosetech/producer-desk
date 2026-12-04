import { describe, expect, it } from "vitest";
import {
  DEFAULT_COLUMN_WIDTHS,
  MARK_TODO_ACTIONS_WIDTH,
  columnsToTemplate,
  parseColumnWidths,
  resizeColumn,
  withMinActionsWidth,
} from "./issueColumns";

describe("resizeColumn", () => {
  it("最小幅を下回らない", () => {
    const w = resizeColumn(DEFAULT_COLUMN_WIDTHS, "status", 10, 1200);
    expect(w.status).toBe(80);
  });

  it("合計幅がコンテナを超えないようクランプする", () => {
    const w = resizeColumn(DEFAULT_COLUMN_WIDTHS, "status", 5000, 900);
    const sum = Object.values(w).reduce((a, b) => a + b, 0);
    expect(sum + 32 + 24 + 12 * 6 + 160).toBeLessThanOrEqual(900);
    expect(w.status).toBeGreaterThan(DEFAULT_COLUMN_WIDTHS.status);
  });

  it("コンテナ幅が不明なら上限を設けない", () => {
    expect(resizeColumn(DEFAULT_COLUMN_WIDTHS, "updated", 400, 0).updated).toBe(
      400,
    );
  });
});

describe("parseColumnWidths", () => {
  it("欠損・不正値は既定幅", () => {
    expect(parseColumnWidths(null)).toEqual(DEFAULT_COLUMN_WIDTHS);
    expect(parseColumnWidths("{bad")).toEqual(DEFAULT_COLUMN_WIDTHS);
    expect(parseColumnWidths("[]")).toEqual(DEFAULT_COLUMN_WIDTHS);
    expect(
      parseColumnWidths(
        JSON.stringify({ ...DEFAULT_COLUMN_WIDTHS, status: "x" }),
      ),
    ).toEqual(DEFAULT_COLUMN_WIDTHS);
    expect(
      parseColumnWidths(
        JSON.stringify({ ...DEFAULT_COLUMN_WIDTHS, status: 1 }),
      ),
    ).toEqual(DEFAULT_COLUMN_WIDTHS);
  });

  it("正しい保存値は復元する", () => {
    const saved = { ...DEFAULT_COLUMN_WIDTHS, status: 150 };
    expect(parseColumnWidths(JSON.stringify(saved))).toEqual(saved);
  });
});

describe("columnsToTemplate", () => {
  it("既定幅は選択チェックボックス列＋従来のgrid定義と一致する", () => {
    expect(columnsToTemplate(DEFAULT_COLUMN_WIDTHS)).toBe(
      "24px 58px minmax(0, 1fr) 116px 44px 78px 142px",
    );
  });
});

describe("withMinActionsWidth", () => {
  it("操作列が狭ければ指定幅まで広げる", () => {
    const w = withMinActionsWidth(
      DEFAULT_COLUMN_WIDTHS,
      MARK_TODO_ACTIONS_WIDTH,
    );
    expect(w.actions).toBe(240);
    expect(w.status).toBe(DEFAULT_COLUMN_WIDTHS.status);
  });

  it("既に広ければそのまま", () => {
    const wide = { ...DEFAULT_COLUMN_WIDTHS, actions: 300 };
    expect(withMinActionsWidth(wide, MARK_TODO_ACTIONS_WIDTH)).toBe(wide);
  });
});
