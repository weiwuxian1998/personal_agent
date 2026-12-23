import { useEffect, useMemo, useRef, useState } from "react";
import DOMPurify from "dompurify";
import { marked } from "marked";
import { fileKind, fileName, fileUrl, shortId } from "./lib.js";
import { WorkerTabPane } from "./Workers.js";
import FileBrowser, { type BrowserTarget } from "./FileBrowser.js";
import { FILE_BROWSER_REF } from "./lib.js";

type ViewMode = "rendered" | "source" | "table";

/** 文本/HTML 预览拉取的体积上限：超过后提示下载，避免把超大文件整段塞进浏览器。 */
const MAX_TEXT_PREVIEW_BYTES = 10 * 1024 * 1024;

/** 面板页签可以是文件，也可以是一个 worker 会话（id 形如 `worker:<task_id>`）。 */
function isWorkerRef(ref: string): boolean {
  return ref.startsWith("worker:");
}

/** 预览里选中文字后交给输入框的引用：带文件路径与起止行号。 */
export interface FileQuote {
  path: string;
  quote: string;
  startLine?: number;
  endLine?: number;
  rect: { left: number; top: number; bottom: number };
}

function formatBytes(n: number): string {
  if (!n) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}

function fileExt(path: string): string {
  const name = fileName(path);
  const dot = name.lastIndexOf(".");
  return dot >= 0 ? name.slice(dot + 1).toLowerCase() : "";
}

function defaultMode(path: string): ViewMode {
  const ext = fileExt(path);
  if (ext === "md" || ext === "markdown" || ext === "html" || ext === "htm") return "rendered";
  if (ext === "csv" || ext === "tsv") return "table";
  return "source";
}

function tabBadge(path: string): string {
  const kind = fileKind(path);
  if (kind === "image") return "IMG";
  if (kind === "pdf") return "PDF";
  if (kind === "video") return "VID";
  if (kind === "audio") return "AUD";
  const ext = fileExt(path);
  if (ext === "md" || ext === "markdown") return "MD";
  if (ext === "html" || ext === "htm") return "HTML";
  return (ext || "TXT").toUpperCase().slice(0, 4);
}

function parseDelimited(text: string, delimiter: string): {
  rows: string[][];
  rowLines: number[];
  truncated: boolean;
} {
  const rows: string[][] = [];
  const rowLines: number[] = [];
  let row: string[] = [];
  let cell = "";
  let quoted = false;
  let truncated = false;
  let line = 1;
  let rowStart = 1;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          cell += '"';
          i += 1;
        } else {
          quoted = false;
        }
      } else {
        cell += ch;
        // 引号内的换行同样占用源码行，行号才不会错位
        if (ch === "\n") line += 1;
      }
      continue;
    }
    if (ch === '"') {
      quoted = true;
    } else if (ch === delimiter) {
      row.push(cell);
      cell = "";
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i += 1;
      row.push(cell);
      rows.push(row);
      rowLines.push(rowStart);
      row = [];
      cell = "";
      line += 1;
      rowStart = line;
      if (rows.length >= 200) {
        truncated = true;
        break;
      }
    } else {
      cell += ch;
    }
  }
  if (!truncated && (cell || row.length)) {
    row.push(cell);
    rows.push(row);
    rowLines.push(rowStart);
  }
  const maxCols = Math.min(30, Math.max(0, ...rows.map((r) => r.length)));
  return { rows: rows.map((r) => r.slice(0, maxCols)), rowLines, truncated };
}

function elementOf(node: Node | null): Element | null {
  if (!node) return null;
  return node.nodeType === Node.ELEMENT_NODE ? (node as Element) : node.parentElement;
}

/** 在 Markdown 块的源码原文里用选中文字收窄行号；匹配不上返回 null（退回整块区间）。 */
function narrowBlockLines(
  raw: string,
  blockStart: number,
  quote: string,
): { start: number; end: number } | null {
  const norm = (s: string) => s.replace(/[\s\u00a0]+/g, " ").trim();
  // 渲染后的文字没有 # * _ ` > | 这些标记，第二次尝试去掉标记再匹配
  const strip = (s: string) => norm(s.replace(/[#*_`>|]/g, ""));
  for (const prepare of [norm, strip]) {
    const spans: Array<[number, number]> = [];
    let hay = "";
    for (const part of raw.split("\n")) {
      if (hay) hay += " ";
      const at = hay.length;
      hay += prepare(part);
      spans.push([at, hay.length]);
    }
    const needle = prepare(quote);
    const idx = needle ? hay.indexOf(needle) : -1;
    if (idx < 0) continue;
    const last = idx + needle.length - 1;
    let from = Math.max(0, spans.findIndex(([s, e]) => idx >= s && idx <= e));
    let to = from;
    for (let i = spans.length - 1; i >= from; i -= 1) {
      if (last >= spans[i][0] && last <= spans[i][1]) {
        to = i;
        break;
      }
    }
    return { start: blockStart + from, end: blockStart + Math.max(from, to) };
  }
  return null;
}

/**
 * 右侧分栏面板：页签里既可以是文件，也可以是一个 worker 会话。
 * 文件页签走 IDE 风格预览；worker 页签把内容交给 WorkerTabPane，容器与页签样式完全一致。
 */
export default function FilePreview({
  refs,
  active,
  workerTitles,
  browserTarget,
  onSelect,
  onClose,
  onQuote,
  onQuoteClear,
  onOpenFile,
  onReveal,
  onRevealInExplorer,
  onJumpToContext,
  onOpenBrowser,
  onBrowserNavigate,
}: {
  refs: string[];
  active: string;
  workerTitles?: Record<string, string>;
  browserTarget?: BrowserTarget | null;
  onSelect: (ref: string) => void;
  onClose: (ref: string) => void;
  onQuote: (quote: FileQuote) => void;
  onQuoteClear: () => void;
  onOpenFile?: (path: string) => void;
  onReveal?: (path: string) => void;
  onRevealInExplorer?: (path: string) => void;
  onJumpToContext?: (path: string) => void;
  onOpenBrowser?: () => void;
  onBrowserNavigate?: (path: string) => void;
}) {
  const path = active;
  const workerTab = isWorkerRef(path);
  const browserTab = path === FILE_BROWSER_REF;
  const kind = fileKind(path);
  const name = fileName(path);
  const src = fileUrl(path);
  const ext = fileExt(path);
  const isMarkdown = ext === "md" || ext === "markdown";
  const isHtml = ext === "html" || ext === "htm";
  const isDelimited = ext === "csv" || ext === "tsv";
  const canToggle = isMarkdown || isHtml || isDelimited;
  const [mode, setMode] = useState<ViewMode>(defaultMode(path));
  const [text, setText] = useState("");
  const [size, setSize] = useState(0);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(kind === "text");

  useEffect(() => {
    setMode(defaultMode(path));
  }, [path]);

  useEffect(() => {
    if (workerTab || kind !== "text") return;
    let alive = true;
    setLoading(true);
    setError("");
    setText("");
    setSize(0);
    fetch(src)
      .then(async (res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const n = Number(res.headers.get("content-length") || 0);
        if (n > MAX_TEXT_PREVIEW_BYTES) throw new Error("文件超过 10 MB，请下载后查看");
        if (alive) setSize(n);
        return res.text();
      })
      .then((body) => {
        if (alive) setText(body);
      })
      .catch((err) => {
        if (alive) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [kind, src, workerTab]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      // 评论浮层打开时，Escape 只关浮层，不关 tab
      if (document.querySelector(".quote-popover")) return;
      onClose(path);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, path]);

  // 按 top-level token 分块渲染 Markdown，给每块标上它在源码里的起止行
  const mdBlocks = useMemo(() => {
    if (!text || !isMarkdown) return [];
    let line = 1;
    return marked.lexer(text).map((token) => {
      const start = line;
      const raw = typeof token.raw === "string" ? token.raw : "";
      const breaks = (raw.match(/\n/g) ?? []).length;
      const end = start + Math.max(0, breaks - (raw.endsWith("\n") ? 1 : 0));
      line = start + breaks;
      return { start, end, raw, html: marked.parser([token]) as string };
    });
  }, [text, isMarkdown]);

  const rendered = useMemo(() => {
    if (!mdBlocks.length) return "";
    return DOMPurify.sanitize(
      mdBlocks
        .map(
          (block) =>
            `<div class="md-block" data-line-start="${block.start}" data-line-end="${block.end}">${block.html}</div>`,
        )
        .join(""),
    );
  }, [mdBlocks]);

  const lines = useMemo(() => text.split("\n").slice(0, 5000), [text]);
  const lineTruncated = text.split("\n").length > 5000;
  const table = useMemo(
    () =>
      isDelimited
        ? parseDelimited(text, ext === "tsv" ? "\t" : ",")
        : { rows: [], rowLines: [], truncated: false },
    [text, ext, isDelimited],
  );
  const badge = tabBadge(path);
  const bodyRef = useRef<HTMLDivElement>(null);

  /** 选中区间 → 源码起止行：源码/表格靠 data-line，Markdown 渲染靠块 + 块内收窄。 */
  function locateSelection(range: Range, quote: string): { start?: number; end?: number } {
    const startEl = elementOf(range.startContainer);
    const endEl = elementOf(range.endContainer);
    if (mode !== "rendered") {
      const a = Number(startEl?.closest("[data-line]")?.getAttribute("data-line") ?? 0);
      const b = Number(endEl?.closest("[data-line]")?.getAttribute("data-line") ?? 0);
      if (!a && !b) return {};
      const s = a || b;
      const e = b || a;
      return { start: Math.min(s, e), end: Math.max(s, e) };
    }
    const blockOf = (el: Element | null) => {
      const box = el?.closest("[data-line-start]");
      if (!box) return null;
      const start = Number(box.getAttribute("data-line-start"));
      const end = Number(box.getAttribute("data-line-end") ?? start);
      return {
        start,
        end,
        raw: mdBlocks.find((item) => item.start === start && item.end === end)?.raw ?? "",
      };
    };
    const from = blockOf(startEl);
    const to = blockOf(endEl);
    if (!from) return to ? { start: to.start, end: to.end } : {};
    if (!to) return { start: from.start, end: from.end };
    if (from.start === to.start) {
      return narrowBlockLines(from.raw, from.start, quote) ?? { start: from.start, end: from.end };
    }
    return { start: from.start, end: Math.max(from.start, to.end) };
  }

  function handleQuoteSelection() {
    if (kind !== "text") return;
    if (mode === "rendered" && isHtml) return; // HTML 预览在 iframe 里，不参与批注
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) return;
    const range = sel.getRangeAt(0);
    const body = bodyRef.current;
    if (!body || !body.contains(range.startContainer) || !body.contains(range.endContainer)) return;
    const quote = sel.toString().replace(/\u00a0/g, " ").trim();
    if (!quote) return;
    const { start, end } = locateSelection(range, quote);
    const rect = range.getBoundingClientRect();
    onQuote({
      path,
      quote,
      startLine: start,
      endLine: end,
      rect: { left: rect.left, top: rect.top, bottom: rect.bottom },
    });
  }

  function switchMode(next: ViewMode) {
    setMode(next);
    onQuoteClear();
  }

  return (
    <aside className="file-panel" role="dialog" aria-label={workerTab ? "Worker 详情" : `文件预览：${name}`}>
      <div className="file-panel-tabs">
        {refs.map((item) => (
          <div
            className={`file-tab ${item === path ? "active" : ""}`}
            key={item}
            onClick={() => {
              onQuoteClear();
              onSelect(item);
            }}
            title={item}
          >
            <span className="file-tab-icon">
              {isWorkerRef(item) ? "WK" : item === FILE_BROWSER_REF ? "DIR" : tabBadge(item)}
            </span>
            <span className="file-tab-name">
              {isWorkerRef(item)
                ? workerTitles?.[item] || shortId(item)
                : item === FILE_BROWSER_REF
                  ? "文件浏览器"
                  : fileName(item)}
            </span>
            <button
              type="button"
              className="file-tab-close"
              onClick={(e) => {
                e.stopPropagation();
                onClose(item);
              }}
              title="关闭"
            >
              ×
            </button>
          </div>
        ))}
        <span className="spacer" />
        {onOpenBrowser && (
          <button
            type="button"
            className="file-icon-btn"
            title="打开文件浏览器"
            aria-label="打开文件浏览器"
            onClick={onOpenBrowser}
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
              <path d="M3 7.5A1.5 1.5 0 0 1 4.5 6h5l2 2H19.5A1.5 1.5 0 0 1 21 9.5v9A1.5 1.5 0 0 1 19.5 20h-15A1.5 1.5 0 0 1 3 18.5z" />
            </svg>
          </button>
        )}
        {!workerTab && !browserTab && <a className="file-icon-btn" href={fileUrl(path, true)} title="下载当前文件">↓</a>}
      </div>

      {workerTab ? (
        <WorkerTabPane id={path} />
      ) : browserTab ? (
        <FileBrowser
          target={browserTarget}
          onNavigate={onBrowserNavigate}
          onOpenFile={(file) => onOpenFile?.(file)}
          onRevealInExplorer={onRevealInExplorer}
        />
      ) : (
        <>
          <div className="file-panel-toolbar">
            <span className="mono file-panel-path" title={path}>{path}</span>
            <span className="spacer" />
            {onJumpToContext && (
              <button
                type="button"
                className="file-tool-btn"
                title="跳转到最近一次带出该文件的对话"
                onClick={() => onJumpToContext(path)}
              >
                最近对话
              </button>
            )}
            {onReveal && (
              <button
                type="button"
                className="file-tool-btn"
                title="在文件浏览器中定位此文件所在目录"
                onClick={() => onReveal(path)}
              >
                定位
              </button>
            )}
            {onRevealInExplorer && (
              <button
                type="button"
                className="file-tool-btn"
                title="在 Windows 资源管理器中显示（可直接复制文件）"
                onClick={() => onRevealInExplorer(path)}
              >
                资源管理器
              </button>
            )}
            {canToggle && (
              <div className="file-segment">
                {isDelimited ? (
                  <>
                    <button type="button" className={mode === "table" ? "active" : ""} onClick={() => switchMode("table")}>表格</button>
                    <button type="button" className={mode === "source" ? "active" : ""} onClick={() => switchMode("source")}>源码</button>
                  </>
                ) : (
                  <>
                    <button type="button" className={mode === "rendered" ? "active" : ""} onClick={() => switchMode("rendered")}>预览</button>
                    <button type="button" className={mode === "source" ? "active" : ""} onClick={() => switchMode("source")}>源码</button>
                  </>
                )}
              </div>
            )}
          </div>

          <div
            className={`file-panel-body ${kind}`}
            ref={bodyRef}
            onMouseUp={handleQuoteSelection}
            onScroll={onQuoteClear}
          >
            {kind === "image" && <img src={src} alt={name} />}
            {kind === "pdf" && <iframe src={src} title={name} />}
            {kind === "video" && <video src={src} controls />}
            {kind === "audio" && <audio src={src} controls />}
            {kind === "other" && (
              <div className="file-panel-empty">
                <div className="file-big-icon">{badge}</div>
                <p>此类型不支持在线预览</p>
                <a className="btn primary" href={fileUrl(path, true)}>下载文件</a>
              </div>
            )}
            {kind === "text" &&
              (loading ? (
                <div className="empty">加载中…</div>
              ) : error ? (
                <div className="empty">{error}</div>
              ) : mode === "rendered" && isMarkdown ? (
                <div className="file-markdown" dangerouslySetInnerHTML={{ __html: rendered }} />
              ) : mode === "rendered" && isHtml ? (
                <iframe className="file-html" title={name} sandbox="" src={src} />
              ) : mode === "table" && isDelimited ? (
                <div className="file-table-wrap">
                  <table className="file-table">
                    <tbody>
                      {table.rows.map((row, rowIndex) => (
                        <tr key={rowIndex} data-line={table.rowLines[rowIndex] ?? rowIndex + 1}>
                          {row.map((cell, cellIndex) => (
                            rowIndex === 0
                              ? <th key={cellIndex}>{cell || "\u00a0"}</th>
                              : <td key={cellIndex}>{cell || "\u00a0"}</td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  {table.truncated && <div className="code-truncated">仅显示前 200 行，完整内容请下载</div>}
                </div>
              ) : (
                <div className="code-view wrap">
                  {lines.map((line, i) => (
                    <div className="code-line" key={i} data-line={i + 1}>
                      <span className="code-ln">{i + 1}</span>
                      <span className="code-text">{line || "\u00a0"}</span>
                    </div>
                  ))}
                  {lineTruncated && <div className="code-truncated">仅显示前 5000 行，完整内容请下载</div>}
                </div>
              ))}
          </div>

          <div className="file-panel-status">
            <span>
              {badge}{size ? ` · ${formatBytes(size)}` : ""}
              {kind === "text" ? ` · ${lines.length}${lineTruncated ? "+" : ""} 行` : ""}
            </span>
            <span className="spacer" />
            <span>{mode === "rendered" && canToggle ? "渲染视图" : mode === "table" ? "表格视图" : "源码视图"}</span>
          </div>
        </>
      )}
    </aside>
  );
}
