/** Excel structural summary: merged ranges, headers, normalized previews, images. */

import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import ExcelJS from "exceljs";
import { describe, expect, it } from "vitest";

import { summarizeExcelFile } from "../excel-summary";

/** 1x1 transparent PNG, just enough for exceljs to embed a real image. */
const PNG_BASE64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==";

describe("summarizeExcelFile", () => {
  it("summarizes a real xlsx with merged cells, headers, data rows and an image", async () => {
    const dir = await mkdtemp(path.join(tmpdir(), "ovo-excel-summary-"));
    const filePath = path.join(dir, "workbook.xlsx");
    try {
      const workbook = new ExcelJS.Workbook();
      const sheet = workbook.addWorksheet("Sales");
      sheet.getRow(1).values = ["Name", "Amount", "Active"];
      sheet.getRow(2).values = ["alpha", 10, true];
      sheet.getRow(3).values = ["beta", 20.5, false];
      sheet.mergeCells("A4:B4");
      sheet.getCell("A4").value = "footer note";
      sheet.getCell("C4").value = new Date("2024-03-01T00:00:00Z");
      sheet.getCell("E2").value = { formula: "SUM(B2:B3)", result: 30.5 };
      const imageId = workbook.addImage({ base64: PNG_BASE64, extension: "png" });
      sheet.addImage(imageId, "D1:E2");
      await workbook.xlsx.writeFile(filePath);

      const summary = await summarizeExcelFile(filePath);

      expect(summary.filePath).toBe(filePath);
      expect(summary.sheets).toHaveLength(1);
      const sales = summary.sheets[0];
      expect(sales.name).toBe("Sales");
      expect(sales.rowCount).toBe(4);
      expect(sales.columnCount).toBe(5);
      expect(sales.mergedCells).toEqual(["A4:B4"]);
      expect(sales.headers).toEqual(["Name", "Amount", "Active", "", ""]);
      expect(sales.previewRows).toEqual([
        ["alpha", 10, true, null, 30.5],
        ["beta", 20.5, false, null, null],
        ["footer note", "footer note", "2024-03-01T00:00:00.000Z", null, null],
      ]);
      expect(sales.imageCount).toBe(1);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  it("bounds preview rows to maxPreviewRows", async () => {
    const dir = await mkdtemp(path.join(tmpdir(), "ovo-excel-summary-"));
    const filePath = path.join(dir, "big.xlsx");
    try {
      const workbook = new ExcelJS.Workbook();
      const sheet = workbook.addWorksheet("Big");
      sheet.getRow(1).values = ["idx"];
      for (let i = 0; i < 25; i++) {
        sheet.getRow(i + 2).values = [i];
      }
      await workbook.xlsx.writeFile(filePath);

      const summary = await summarizeExcelFile(filePath, 5);

      expect(summary.sheets).toHaveLength(1);
      const big = summary.sheets[0];
      expect(big.headers).toEqual(["idx"]);
      expect(big.rowCount).toBe(26);
      expect(big.previewRows).toHaveLength(5);
      expect(big.previewRows[0]).toEqual([0]);
      expect(big.previewRows[4]).toEqual([4]);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
});
