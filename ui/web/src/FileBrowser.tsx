import { useCallback, useEffect, useState } from "react";
import type { FsEntry } from "@personal-assistant/client";
import { client } from "./lib.js";

/** 右侧面板「文件浏览器」页签：目录树懒加载 + 路径跳转 + 定位当前文件。 */
export interface BrowserTarget {
  path: string;
  seq: number;
}

function fmtSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  return `${(bytes / 1024 / 1024 / 1024).toFixed(1)} GB`;
}

const ICON_PROPS = {
  viewBox: "0 0 24 24",
  fill: "none",
  stroke: "currentColor",
  strokeWidth: 1.7,
  strokeLinecap: "round",
  strokeLinejoin: "round",
} as const;

function FolderIcon({ open }: { open: boolean }) {
  return (
    <svg {...ICON_PROPS} width="14" height="14">
      {open ? (
        <path d="M3 8V6.5A1.5 1.5 0 0 1 4.5 5h5l2 2h8A1.5 1.5 0 0 1 21 8.5V9H7l-2 10H4.6A1.6 1.6 0 0 1 3 17.4zM7 9h14l-3 10H4z" />
      ) : (
        <path d="M3 7.5A1.5 1.5 0 0 1 4.5 6h5l2 2H19.5A1.5 1.5 0 0 1 21 9.5v9A1.5 1.5 0 0 1 19.5 20h-15A1.5 1.5 0 0 1 3 18.5z" />
      )}
    </svg>
  );
}

function FileIcon() {
  return (
    <svg {...ICON_PROPS} width="14" height="14">
      <path d="M14 3H7.5A1.5 1.5 0 0 0 6 4.5v15A1.5 1.5 0 0 0 7.5 21h9a1.5 1.5 0 0 0 1.5-1.5V7z" />
      <path d="M14 3v4.5h4.5" />
    </svg>
  );
}

function FsNode({
  entry,
  depth,
  focus,
  onOpenFile,
  onRevealInExplorer,
}: {
  entry: FsEntry;
  depth: number;
  focus: string;
  onOpenFile: (path: string) => void;
  onRevealInExplorer?: (path: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [children, setChildren] = useState<FsEntry[] | null>(null);
  const [truncated, setTruncated] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  async function toggle() {
    if (!entry.is_dir) return;
    if (open) {
      setOpen(false);
      return;
    }
    setOpen(true);
    if (children !== null) return;
    setLoading(true);
    setError("");
    try {
      const res = await client.fsList(entry.path);
      if (!res.ok) throw new Error(res.message || res.error || "读取目录失败");
      setChildren(res.entries ?? []);
      setTruncated(Boolean(res.truncated));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="fb-node">
      <div
        className={`fb-row-wrap${focus === entry.path ? " focus" : ""}`}
        style={{ paddingLeft: 8 + depth * 14 }}
      >
        <button
          type="button"
          className={`fb-row ${entry.is_dir ? "dir" : "file"}`}
          title={entry.path}
          onClick={() => (entry.is_dir ? void toggle() : onOpenFile(entry.path))}
        >
          <span className={`fb-caret${open ? " open" : ""}`} aria-hidden="true">
            {entry.is_dir ? "▸" : ""}
          </span>
          <span className="fb-icon" aria-hidden="true">
            {entry.is_dir ? <FolderIcon open={open} /> : <FileIcon />}
          </span>
          <span className="fb-name">{entry.name}</span>
          {!entry.is_dir && <span className="fb-size">{fmtSize(entry.size)}</span>}
        </button>
        {onRevealInExplorer && (
          <button
            type="button"
            className="fb-row-reveal"
            title="在 Windows 资源管理器中显示（可直接复制）"
            aria-label="在资源管理器中显示"
            onClick={(e) => {
              e.stopPropagation();
              onRevealInExplorer(entry.path);
            }}
          >
            ↗
          </button>
        )}
      </div>
      {open && (
        <div className="fb-children">
          {loading && <div className="fb-note" style={{ paddingLeft: 8 + (depth + 1) * 14 }}>加载中…</div>}
          {error && <div className="fb-note error" style={{ paddingLeft: 8 + (depth + 1) * 14 }}>{error}</div>}
          {!loading && !error && children && children.length === 0 && (
            <div className="fb-note" style={{ paddingLeft: 8 + (depth + 1) * 14 }}>空目录</div>
          )}
          {!loading && !error && children?.map((child) => (
            <FsNode
              key={child.path}
              entry={child}
              depth={depth + 1}
              focus={focus}
              onOpenFile={onOpenFile}
              onRevealInExplorer={onRevealInExplorer}
            />
          ))}
          {truncated && (
            <div className="fb-note" style={{ paddingLeft: 8 + (depth + 1) * 14 }}>
              仅显示前 1000 项
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export default function FileBrowser({
  target,
  onNavigate,
  onOpenFile,
  onRevealInExplorer,
}: {
  target?: BrowserTarget | null;
  onNavigate?: (path: string) => void;
  onOpenFile: (path: string) => void;
  onRevealInExplorer?: (path: string) => void;
}) {
  const [path, setPath] = useState("");
  const [parent, setParent] = useState<string | null>(null);
  const [entries, setEntries] = useState<FsEntry[]>([]);
  const [focus, setFocus] = useState("");
  const [truncated, setTruncated] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [draft, setDraft] = useState("");
  const [treeEpoch, setTreeEpoch] = useState(0);

  const load = useCallback(async (wanted: string) => {
    setLoading(true);
    setError("");
    try {
      const res = await client.fsList(wanted || undefined);
      if (!res.ok) throw new Error(res.message || res.error || "列目录失败");
      const nextPath = res.path || "";
      setPath(nextPath);
      setParent(res.parent ?? null);
      setEntries(res.entries ?? []);
      setFocus(res.focus || "");
      setTruncated(Boolean(res.truncated));
      setDraft(nextPath);
      setTreeEpoch((n) => n + 1);
      onNavigate?.(nextPath);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [onNavigate]);

  // 外部「定位文件」/ 打开页签时按 seq 触发加载；目录内导航直接调 load，不重复触发
  useEffect(() => {
    void load(target?.path ?? "");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [target?.seq]);

  return (
    <>
      <div className="file-panel-toolbar fb-toolbar">
        <button
          type="button"
          className="file-tool-btn"
          disabled={!parent}
          title="上一级目录"
          onClick={() => { if (parent) void load(parent); }}
        >
          ↑ 上级
        </button>
        <form
          className="fb-path-form"
          onSubmit={(e) => {
            e.preventDefault();
            void load(draft.trim());
          }}
        >
          <input
            className="fb-path-input mono"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            placeholder="输入目录或文件路径，回车跳转"
            spellCheck={false}
          />
        </form>
        <button type="button" className="file-tool-btn" onClick={() => void load(draft.trim())}>前往</button>
        <button type="button" className="file-tool-btn" title="回到默认工作区" onClick={() => void load("")}>工作区</button>
        <button type="button" className="file-tool-btn" onClick={() => void load(path)}>刷新</button>
        {onRevealInExplorer && (
          <button
            type="button"
            className="file-tool-btn"
            title={focus ? "在 Windows 资源管理器中显示选中的文件" : "在 Windows 资源管理器中打开当前目录"}
            disabled={!path}
            onClick={() => onRevealInExplorer(focus || path)}
          >
            资源管理器
          </button>
        )}
      </div>
      <div className="file-panel-body fb-body">
        {loading ? (
          <div className="empty">加载中…</div>
        ) : error ? (
          <div className="empty">{error}</div>
        ) : entries.length === 0 ? (
          <div className="empty">空目录</div>
        ) : (
          <div className="fb-tree" key={treeEpoch}>
            {entries.map((entry) => (
              <FsNode
                key={entry.path}
                entry={entry}
                depth={0}
                focus={focus}
                onOpenFile={onOpenFile}
                onRevealInExplorer={onRevealInExplorer}
              />
            ))}
            {truncated && <div className="fb-note">目录项超过 1000 个，仅显示前 1000 项；请用路径栏输入更具体的目录。</div>}
          </div>
        )}
      </div>
      <div className="file-panel-status">
        <span className="mono fb-status-path" title={path}>{path || "-"}</span>
        <span className="spacer" />
        <span>
          {entries.length} 项
          {focus ? ` · 已定位 ${focus.split(/[\\/]/).pop()}` : ""}
          {truncated ? " · 已截断" : ""}
        </span>
      </div>
    </>
  );
}
