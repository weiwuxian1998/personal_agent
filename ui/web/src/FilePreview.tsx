import { useEffect, useMemo, useState } from "react";
import DOMPurify from "dompurify";
import { marked } from "marked";
import { fileKind, fileName, fileUrl } from "./lib.js";

type ViewMode = "rendered" | "source" | "table";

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

function parseDelimited(text: string, delimiter: string): { rows: string[][]; truncated: boolean } {
  const rows: string[][] = [];
  let row: string[] = [];
  let cell = "";
  let quoted = false;
  let truncated = false;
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
      row = [];
      cell = "";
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
  }
  const maxCols = Math.min(30, Math.max(0, ...rows.map((r) => r.length)));
  return { rows: rows.map((r) => r.slice(0, maxCols)), truncated };
}

/** 右侧分栏文件预览：多 tab，IDE 风格行号，Markdown/HTML/CSV 可切换视图。 */
export default function FilePreview({
  paths,
  active,
  onSelect,
  onClose,
}: {
  paths: string[];
  active: string;
  onSelect: (path: string) => void;
  onClose: (path: string) => void;
}) {
  const path = active;
  const kind = fileKind(path);
  const name = fileName(path);
  const src = fileUrl(path);
  const ext = fileExt(path);
  const isMarkdown = ext === "md" || ext === "markdown";
  const isHtml = ext === "html" || ext === "htm";
  const isDelimited = ext === "csv" || ext === "tsv";
  const canToggle = isMarkdown || isHtml || isDelimited;
  const [mode, setMode] = useState<ViewMode>(defaultMode(path));
  const [wrap, setWrap] = useState(true);
  const [text, setText] = useState("");
  const [size, setSize] = useState(0);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(kind === "text");

  useEffect(() => {
    setMode(defaultMode(path));
  }, [path]);

  useEffect(() => {
    if (kind !== "text") return;
    let alive = true;
    setLoading(true);
    setError("");
    setText("");
    setSize(0);
    fetch(src)
      .then(async (res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const n = Number(res.headers.get("content-length") || 0);
        if (n > 1_500_000) throw new Error("文件超过 1.5 MB，请下载后查看");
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
  }, [kind, src]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose(path);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, path]);

  const rendered = useMemo(() => {
    if (!text || !isMarkdown) return "";
    return DOMPurify.sanitize(marked.parse(text, { async: false }) as string);
  }, [text, isMarkdown]);

  const lines = useMemo(() => text.split("\n").slice(0, 5000), [text]);
  const lineTruncated = text.split("\n").length > 5000;
  const table = useMemo(
    () => (isDelimited ? parseDelimited(text, ext === "tsv" ? "\t" : ",") : { rows: [], truncated: false }),
    [text, ext, isDelimited],
  );
  const badge = tabBadge(path);

  return (
    <aside className="file-panel" role="dialog" aria-label={`文件预览：${name}`}>
      <div className="file-panel-tabs">
        {paths.map((item) => (
          <div
            className={`file-tab ${item === path ? "active" : ""}`}
            key={item}
            onClick={() => onSelect(item)}
            title={item}
          >
            <span className="file-tab-icon">{tabBadge(item)}</span>
            <span className="file-tab-name">{fileName(item)}</span>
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
        <a className="file-icon-btn" href={fileUrl(path, true)} title="下载当前文件">↓</a>
      </div>

      <div className="file-panel-toolbar">
        <span className="mono file-panel-path" title={path}>{path}</span>
        <span className="spacer" />
        {canToggle && (
          <div className="file-segment">
            {isDelimited ? (
              <>
                <button type="button" className={mode === "table" ? "active" : ""} onClick={() => setMode("table")}>表格</button>
                <button type="button" className={mode === "source" ? "active" : ""} onClick={() => setMode("source")}>源码</button>
              </>
            ) : (
              <>
                <button type="button" className={mode === "rendered" ? "active" : ""} onClick={() => setMode("rendered")}>预览</button>
                <button type="button" className={mode === "source" ? "active" : ""} onClick={() => setMode("source")}>源码</button>
              </>
            )}
          </div>
        )}
        {kind === "text" && (
          <button type="button" className="file-tool-btn" onClick={() => setWrap((v) => !v)}>
            {wrap ? "不换行" : "自动换行"}
          </button>
        )}
      </div>

      <div className={`file-panel-body ${kind}`}>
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
                    <tr key={rowIndex}>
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
            <div className={`code-view ${wrap ? "wrap" : ""}`}>
              {lines.map((line, i) => (
                <div className="code-line" key={i}>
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
    </aside>
  );
}
