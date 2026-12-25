/**
 * Lightweight Excel structural summary — pure Node helper built on exceljs.
 *
 * Reads an .xlsx workbook and returns a compact structural overview of every
 * worksheet: the sheet name, its dimensions, merged-cell ranges, the first
 * non-empty row exposed as `headers`, a bounded preview of the rows that
 * follow, and the count of embedded images. Every preview value is normalized
 * to `string | number | boolean | null`; formula, rich-text, hyperlink, error
 * and Date objects are flattened cleanly instead of leaking into the summary.
 *
 * Large workbooks (>= STREAMING_EXCEL_THRESHOLD_BYTES) automatically switch to
 * `ExcelJS.stream.xlsx.WorkbookReader` so multi-hundred-MB spreadsheets can be
 * previewed in bounded memory without OOMing the Electron/Node client.
 *
 * Zero Electron/X11 dependencies, so the Electron desktop and the headless
 * Linux CLI share it 100%.
 */

import * as fs from "node:fs/promises";
import ExcelJS from "exceljs";

/** Workbooks at or above this size use streaming WorkbookReader to avoid OOM. */
export const STREAMING_EXCEL_THRESHOLD_BYTES = 5 * 1024 * 1024;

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
  /** True when the sheet was scanned with streaming WorkbookReader. */
  streamed?: boolean;
}

export interface ExcelSummary {
  /** Path of the summarized workbook. */
  filePath: string;
  /** One summary per worksheet, in workbook order. */
  sheets: SheetSummary[];
  /** True when streaming mode was used for the workbook. */
  streamed?: boolean;
}

export interface SummarizeExcelOptions {
  /** Force streaming mode regardless of file size (useful for tests/large files). */
  streaming?: boolean;
  /** Override the byte threshold for switching to streaming mode. */
  streamingThresholdBytes?: number;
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

/** Build the structural summary for a single worksheet (in-memory workbook). */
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

/** Extract normalized primitive values from a streamed ExcelJS Row. */
function extractStreamRowValues(row: ExcelJS.Row): PrimitiveValue[] {
  const raw = row.values;
  if (!Array.isArray(raw) || raw.length <= 1) return [];
  // ExcelJS row.values is 1-indexed (index 0 is undefined).
  const out: PrimitiveValue[] = [];
  for (let col = 1; col < raw.length; col++) {
    out.push(normalizeCellValue(raw[col]));
  }
  return out;
}

/**
 * Streaming summary using `ExcelJS.stream.xlsx.WorkbookReader` — constant
 * memory even for huge (>5 MiB / 100k+ row) .xlsx files.
 */
export async function summarizeExcelFileStreaming(
  filePath: string,
  maxPreviewRows = 20,
): Promise<ExcelSummary> {
  const sheets: SheetSummary[] = [];
  const reader = new ExcelJS.stream.xlsx.WorkbookReader(filePath, {
    sharedStrings: "cache",
    hyperlinks: "ignore",
    styles: "ignore",
    worksheets: "emit",
  });
  // Guard against ExcelJS 4.4 bug where zip entries place sheet1.xml before
  // xl/workbook.xml, leaving `reader.model` undefined in `_parseWorksheet`.
  const readerInternal = reader as unknown as { model?: { sheets?: unknown[] } };
  if (!readerInternal.model) {
    readerInternal.model = { sheets: [] };
  }

  const limit = Math.max(0, maxPreviewRows);
  for await (const worksheetReader of reader) {
    const name =
      typeof (worksheetReader as unknown as { name?: unknown }).name === "string"
        ? ((worksheetReader as unknown as { name: string }).name || `Sheet${sheets.length + 1}`)
        : `Sheet${sheets.length + 1}`;

    let rowCount = 0;
    let columnCount = 0;
    let headerFound = false;
    let headerValues: PrimitiveValue[] = [];
    const previewRows: Array<Array<PrimitiveValue>> = [];

    for await (const row of worksheetReader) {
      rowCount = Math.max(rowCount, typeof row.number === "number" ? row.number : rowCount + 1);
      const values = extractStreamRowValues(row);
      if (values.length > columnCount) {
        columnCount = values.length;
      }
      if (!headerFound) {
        if (hasContent(values)) {
          headerFound = true;
          headerValues = values;
        }
      } else if (previewRows.length < limit) {
        previewRows.push(values);
      }
    }

    // Pad header and preview rows to consistent columnCount.
    const width = Math.max(columnCount, headerValues.length);
    const headers = Array.from({ length: width }, (_, i) => {
      const v = headerValues[i];
      return v === null || v === undefined ? "" : String(v);
    });
    const normalizedPreview = previewRows.map((r) =>
      Array.from({ length: width }, (_, i) => (i < r.length ? r[i] : null)),
    );

    sheets.push({
      name,
      rowCount,
      columnCount: width,
      mergedCells: [],
      headers,
      previewRows: normalizedPreview,
      imageCount: 0,
      streamed: true,
    });
  }

  return { filePath, sheets, streamed: true };
}

/**
 * Summarize an .xlsx workbook: one structural SheetSummary per worksheet.
 * `maxPreviewRows` bounds how many rows after the header row are included
 * (default 20). Automatically uses streaming WorkbookReader for large files.
 */
export async function summarizeExcelFile(
  filePath: string,
  maxPreviewRows = 20,
  options?: SummarizeExcelOptions,
): Promise<ExcelSummary> {
  const threshold = options?.streamingThresholdBytes ?? STREAMING_EXCEL_THRESHOLD_BYTES;
  let useStreaming = Boolean(options?.streaming);
  if (!useStreaming) {
    try {
      const stat = await fs.stat(filePath);
      if (stat.size >= threshold) {
        useStreaming = true;
      }
    } catch {
      // Let ExcelJS surface any ENOENT/permission error naturally.
    }
  }
  if (useStreaming) {
    return summarizeExcelFileStreaming(filePath, maxPreviewRows);
  }
  const workbook = new ExcelJS.Workbook();
  await workbook.xlsx.readFile(filePath);
  return {
    filePath,
    sheets: workbook.worksheets.map((ws) => summarizeWorksheet(ws, maxPreviewRows)),
    streamed: false,
  };
}

function escapeMdCell(value: PrimitiveValue): string {
  if (value === null || value === undefined) return "";
  return String(value).replace(/\r?\n/g, " ").replace(/\|/g, "\\|").slice(0, 120);
}

/** Render an ExcelSummary as compact Markdown tables (matching server parse_document output). */
export function formatExcelSummaryMarkdown(summary: ExcelSummary): string {
  const sheetNames = summary.sheets.map((s) => s.name);
  const modeNote = summary.streamed ? " [streaming preview]" : "";
  const lines: string[] = [
    `Excel workbook${modeNote} — sheets (${sheetNames.length}): ${sheetNames.join(", ")}`,
  ];

  for (const sheet of summary.sheets) {
    lines.push(
      `\n### Sheet: ${sheet.name} (rows=${sheet.rowCount}, cols=${sheet.columnCount}, images=${sheet.imageCount})`,
    );
    if (sheet.mergedCells.length > 0) {
      lines.push(`Merged cells: ${sheet.mergedCells.slice(0, 30).join(", ")}`);
    }
    if (sheet.headers.length === 0) {
      lines.push("(empty sheet)");
      continue;
    }
    lines.push(`| ${sheet.headers.map((h) => escapeMdCell(h)).join(" | ")} |`);
    lines.push(`| ${sheet.headers.map(() => "---").join(" | ")} |`);
    for (const row of sheet.previewRows) {
      const cells = sheet.headers.map((_, idx) => escapeMdCell(idx < row.length ? row[idx] : null));
      lines.push(`| ${cells.join(" | ")} |`);
    }
    if (sheet.rowCount > 1 + sheet.previewRows.length) {
      lines.push(
        `... showing ${sheet.previewRows.length} of ${sheet.rowCount} rows ` +
          "(for full slicing, filtering, or aggregation on large spreadsheets, run a Python/Node script via `execute` with `target_device`).",
      );
    }
  }
  return lines.join("\n");
}
