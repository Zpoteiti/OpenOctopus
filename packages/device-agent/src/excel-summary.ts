/**
 * Lightweight Excel structural summary — pure Node helper built on exceljs.
 *
 * Reads an .xlsx workbook and returns a compact structural overview of every
 * worksheet: the sheet name, its dimensions, merged-cell ranges, the first
 * non-empty row exposed as `headers`, a bounded preview of the rows that
 * follow, and the count of embedded images. Every preview value is normalized
 * to `string | number | boolean | null`; formula, rich-text, hyperlink, error
 * and Date objects are flattened cleanly instead of leaking into the summary.
 * Zero Electron/X11 dependencies, so the Electron desktop and the headless
 * Linux CLI share it 100%.
 */

import ExcelJS from "exceljs";

export interface SheetSummary {
  /** Worksheet name. */
  name: string;
  /** Row count of the worksheet (last row that exists in the sheet). */
  rowCount: number;
  /** Column count of the worksheet (widest row in the sheet). */
  columnCount: number;
  /** Merged-cell ranges, e.g. ["A1:B2"]. */
  mergedCells: string[];
  /** The first non-empty row, stringified ("" for empty cells). */
  headers: string[];
  /** Up to `maxPreviewRows` rows after the header, normalized per cell. */
  previewRows: Array<Array<string | number | boolean | null>>;
  /** Number of embedded images on the worksheet. */
  imageCount: number;
}

export interface ExcelSummary {
  /** Path of the summarized workbook. */
  filePath: string;
  /** One summary per worksheet, in workbook order. */
  sheets: SheetSummary[];
}

/** Cell value after normalization — the only shapes summaries expose. */
type PrimitiveValue = string | number | boolean | null;

/**
 * Flatten any exceljs cell value into a primitive. Handles Date instances
 * (ISO string), formula/sharedFormula objects (prefers the cached result,
 * falls back to the formula text), richText runs (concatenated), hyperlinks
 * (visible text, falling back to the URL) and error values (#N/A & friends).
 * null/undefined become null; anything unrecognized degrades to its string
 * form so a summary never throws on exotic cells.
 */
function normalizeCellValue(value: unknown): PrimitiveValue {
  if (value === null || value === undefined) return null;
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return value;
  }
  if (value instanceof Date) return value.toISOString();
  if (typeof value === "object") {
    const obj = value as Record<string, unknown>;
    if (Array.isArray(obj.richText)) {
      return obj.richText
        .map((part) => {
          const text = (part as { text?: unknown } | null | undefined)?.text;
          return typeof text === "string" ? text : "";
        })
        .join("");
    }
    if ("formula" in obj || "sharedFormula" in obj) {
      if (obj.result !== undefined) return normalizeCellValue(obj.result);
      const formula = obj.formula ?? obj.sharedFormula;
      return typeof formula === "string" ? formula : null;
    }
    if (typeof obj.error === "string") return obj.error;
    if (typeof obj.text === "string") return obj.text;
    if (typeof obj.hyperlink === "string") return obj.hyperlink;
  }
  return String(value);
}

/** True when at least one cell carries visible content (non-null, non-blank). */
function hasContent(values: readonly PrimitiveValue[]): boolean {
  return values.some((value) => value !== null && String(value).trim() !== "");
}

/** Read one row into a columnCount-wide array of normalized primitives. */
function readRow(ws: ExcelJS.Worksheet, rowNumber: number, columnCount: number): PrimitiveValue[] {
  const row = ws.getRow(rowNumber);
  const values: PrimitiveValue[] = [];
  for (let col = 1; col <= columnCount; col++) {
    const cell = row.findCell(col);
    values.push(cell ? normalizeCellValue(cell.value) : null);
  }
  return values;
}

/** Build the structural summary for a single worksheet. */
function summarizeWorksheet(ws: ExcelJS.Worksheet, maxPreviewRows: number): SheetSummary {
  const rowCount = ws.rowCount;
  const columnCount = ws.columnCount;
  const modelMerges: unknown = ws.model.merges;
  const mergedCells = Array.isArray(modelMerges) ? modelMerges.map((range) => String(range)) : [];

  // The first non-empty row doubles as the header row.
  let headerRowNumber = 0;
  let headerValues: PrimitiveValue[] = [];
  for (let rowNumber = 1; rowNumber <= rowCount; rowNumber++) {
    const values = readRow(ws, rowNumber, columnCount);
    if (hasContent(values)) {
      headerRowNumber = rowNumber;
      headerValues = values;
      break;
    }
  }
  const headers = headerValues.map((value) => (value === null ? "" : String(value)));

  const previewRows: Array<Array<PrimitiveValue>> = [];
  const previewLimit = Math.min(rowCount, headerRowNumber + Math.max(0, maxPreviewRows));
  for (let rowNumber = headerRowNumber + 1; rowNumber <= previewLimit; rowNumber++) {
    previewRows.push(readRow(ws, rowNumber, columnCount));
  }

  return {
    name: ws.name,
    rowCount,
    columnCount,
    mergedCells,
    headers,
    previewRows,
    imageCount: ws.getImages().length,
  };
}

/**
 * Summarize an .xlsx workbook: one structural SheetSummary per worksheet.
 * `maxPreviewRows` bounds how many rows after the header row are included
 * (default 20).
 */
export async function summarizeExcelFile(filePath: string, maxPreviewRows = 20): Promise<ExcelSummary> {
  const workbook = new ExcelJS.Workbook();
  await workbook.xlsx.readFile(filePath);
  return {
    filePath,
    sheets: workbook.worksheets.map((ws) => summarizeWorksheet(ws, maxPreviewRows)),
  };
}
