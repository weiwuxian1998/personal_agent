import { useEffect, useMemo, useRef, useState } from "react";
import type {
  ClipboardEvent as ReactClipboardEvent,
  DragEvent as ReactDragEvent,
  MouseEvent as ReactMouseEvent,
} from "react";
import DOMPurify from "dompurify";
import { marked } from "marked";
import type { SessionItem, StatusSnapshot, StreamEvent } from "@personal-assistant/client";
import { client, compactPath, fileName, fmtTime, SESSION_STATUS_LABEL, shortId, userText } from "./lib.js";
import FilePreview, { type FileQuote } from "./FilePreview.js";

interface ChatFile { path: string; origin: "product" | "attachment" }
interface ChatMsg {
  key: string;
  role: "user" | "assistant";
  text: string;
  ts: string;
  via: string;
  trace: string;
  files: ChatFile[];
}

interface QuoteSource { path: string; startLine?: number; endLine?: number }
interface QuoteComment { id: string; quote: string; text: string; source?: QuoteSource }
interface ChatAttachment { id: string; name: string; path: string; source: "upload" | "local"; size?: number }

/** 对话里的 worker 入口：只有标题与状态，结果/进度正文仍由 router 复述。 */
interface WorkerRef { id: string; title: string; status: string; ts: string; resumed?: boolean }

/** 还「在进行中」的会话状态：这些才需要继续轮询刷新，也才显示转圈。 */
const LIVE_STATUS = new Set(["running", "waiting_router", "idle"]);

const MAX_UPLOAD_BYTES = 25 * 1024 * 1024;
const MAX_QUOTE_CHARS = 1200;
/** 跳转后目标消息的高亮时长；返回入口的存活时间（要留给用户点）。 */
const FLASH_MS = 1600;
const BACK_HINT_MS = 8000;

/** 引用原文超过上限时截断，并在正文里标注，避免模型误以为原文到此为止。 */
function clampQuote(text: string): string {
  if (text.length <= MAX_QUOTE_CHARS) return text;
  return `${text.slice(0, MAX_QUOTE_CHARS)}\n…（原文过长已截断）`;
}

/** 引用出处的行号后缀：单行 #L12，多行 #L12-L18，没有行号则只留路径。 */
function locLabel(src: QuoteSource): string {
  if (!src.startLine) return "";
  return src.endLine && src.endLine > src.startLine
    ? `#L${src.startLine}-L${src.endLine}`
    : `#L${src.startLine}`;
}

/** 把引用评论拼成发给模型的文本块（真正进入 user_message 内容，不只是前端展示）。 */
function composeQuotes(quotes: QuoteComment[]): string {
  return quotes
    .map((q) => {
      const quoted = q.quote.split("\n").map((line) => `> ${line}`).join("\n");
      const head = q.source ? `【引用评论 · ${q.source.path}${locLabel(q.source)}】` : "【引用评论】";
      return `${head}\n${quoted}\n\n评论：${q.text}`;
    })
    .join("\n\n");
}

/** 评论浮层贴着选区定位，超出视口时翻到上方。 */
function popoverPos(rect: { left: number; top: number; bottom: number }) {
  const width = 340;
  const height = 208;
  return {
    left: Math.min(Math.max(rect.left, 8), window.innerWidth - width - 8),
    top: rect.bottom + height + 16 < window.innerHeight
      ? rect.bottom + 8
      : Math.max(8, rect.top - height - 8),
  };
}

function MarkdownBody({ text }: { text: string }) {
  const html = useMemo(() => {
    try {
      return DOMPurify.sanitize(
        marked.parse(text, { gfm: true, breaks: true, async: false }) as string,
      );
    } catch {
      return DOMPurify.sanitize(text);
    }
  }, [text]);
  return <div className="md-body" dangerouslySetInnerHTML={{ __html: html }} />;
}

const FILE_ICON_PROPS = {
  viewBox: "0 0 24 24",
  fill: "none",
  stroke: "currentColor",
  strokeWidth: 1.7,
  strokeLinecap: "round",
  strokeLinejoin: "round",
} as const;

/** 真附件卡片：单色小图标 + 等宽字体路径，悬停才有轻微反馈。 */
function FileCard({ file, onOpen }: { file: ChatFile; onOpen: (path: string) => void }) {
  return (
    <button
      type="button"
      className={`file-ref ${file.origin}`}
      title={file.path}
      onClick={() => onOpen(file.path)}
    >
      <span className="file-ref-icon" aria-hidden="true">
        {file.origin === "attachment" ? (
          <svg {...FILE_ICON_PROPS}>
            <path d="M20 11.5 12.3 19a5 5 0 0 1-7-7l8.1-8a3.4 3.4 0 0 1 4.8 4.8l-8 8a1.7 1.7 0 0 1-2.4-2.4l7.3-7.3" />
          </svg>
        ) : (
          <svg {...FILE_ICON_PROPS}>
            <path d="M14 3H7.5A1.5 1.5 0 0 0 6 4.5v15A1.5 1.5 0 0 0 7.5 21h9a1.5 1.5 0 0 0 1.5-1.5V7z" />
            <path d="M14 3v4.5h4.5" />
          </svg>
        )}
      </span>
      <span className="file-ref-path">{compactPath(file.path)}</span>
    </button>
  );
}

/**
 * 回复里的 worker 入口：一个可点的胶囊（图标 + 标题 + 运行中转圈）加右侧状态。
 * 只做入口，不渲染 worker 的结果/进度正文——那是 router 该复述的内容。
 */
function WorkerRefs({ workers, onOpen }: { workers: WorkerRef[]; onOpen: (id: string) => void }) {
  if (workers.length === 0) return null;
  return (
    <div className="worker-refs" data-copy-skip>
      {workers.map((w) => {
        const live = LIVE_STATUS.has(w.status);
        return (
          <div className="worker-ref-row" key={w.id}>
            <button
              type="button"
              className="worker-ref"
              title={`${w.title}（${w.id}）`}
              onClick={() => onOpen(w.id)}
            >
              <span className="worker-ref-icon" aria-hidden="true">
                <svg {...FILE_ICON_PROPS}>
                  <rect x="4" y="6" width="16" height="12" rx="2.5" />
                  <rect x="9.5" y="11" width="5" height="2.6" rx="0.8" />
                </svg>
              </span>
              <span className="worker-ref-title">{w.title}</span>
              {live && <span className="worker-ref-spin" aria-hidden="true" />}
            </button>
            <span className="worker-ref-meta">
              {w.resumed ? "复用 · " : ""}
              {SESSION_STATUS_LABEL[w.status] ?? w.status}
              {w.ts ? ` · ${fmtTime(w.ts)}` : ""}
            </span>
          </div>
        );
      })}
    </div>
  );
}

function fileToDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(reader.error || new Error("读取文件失败"));
    reader.readAsDataURL(file);
  });
}

/** 只把“整段粘贴就是一个本地绝对路径”识别为附件，避免误伤普通文本。 */
function localPathFromPaste(text: string): string | null {
  const raw = text.trim();
  if (!raw || raw.includes("\n") || raw.includes("\r")) return null;
  let value = raw.startsWith("@") ? raw.slice(1).trim() : raw;
  if (
    (value.startsWith('"') && value.endsWith('"')) ||
    (value.startsWith("'") && value.endsWith("'"))
  ) {
    value = value.slice(1, -1);
  }
  return /^[A-Za-z]:[\\/]/.test(value) ? value : null;
}



/**
 * 文件卡片的唯一来源是事件里的 `products` / `attachments`。
 * 正文里提到的文件名只是文字，不做猜测、不生成卡片，避免点开 404。
 */
function payloadFiles(p: Record<string, unknown>): ChatFile[] {
  const pick = (value: unknown, origin: ChatFile["origin"]): ChatFile[] =>
    (Array.isArray(value) ? value : [])
      .map((item) => String(item))
      .filter(Boolean)
      .map((path) => ({ path, origin }));
  const seen = new Set<string>();
  return [...pick(p.products, "product"), ...pick(p.attachments, "attachment")].filter((f) => {
    if (seen.has(f.path)) return false;
    seen.add(f.path);
    return true;
  });
}

function toChat(e: StreamEvent): ChatMsg | null {
  const p = e.event.payload as Record<string, unknown>;
  if (e.stream === "router" && e.event.type === "user_message") {
    const text = userText(String(p.text ?? ""));
    return {
      key: `r:${e.entry_id}`,
      role: "user",
      text,
      ts: e.event.ts,
      trace: e.event.trace_id,
      via: p.channel === "web" ? "网页" : "飞书",
      files: payloadFiles(p),
    };
  }
  if (e.stream === "outbox" && e.event.type === "router_message") {
    if (p.kind === "web_echo") return null;
    const text = String(p.text ?? "");
    return {
      key: `o:${e.entry_id}`,
      role: "assistant",
      text,
      ts: e.event.ts,
      trace: e.event.trace_id,
      via: "飞书",
      files: payloadFiles(p),
    };
  }
  return null;
}

export default function Overview({ status, events }: { status: StatusSnapshot | null; events: StreamEvent[] }) {
  const [seed, setSeed] = useState<StreamEvent[]>([]);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState("");
  const [sendInfo, setSendInfo] = useState("");
  const [attachments, setAttachments] = useState<ChatAttachment[]>([]);
  const [uploading, setUploading] = useState(false);
  const [attachError, setAttachError] = useState("");
  const [previews, setPreviews] = useState<string[]>([]);
  const [activePreview, setActivePreview] = useState<string | null>(null);
  const preview = activePreview;
  const [previewRatio, setPreviewRatio] = useState(0.5);
  const [quoteComments, setQuoteComments] = useState<QuoteComment[]>([]);
  const [selComment, setSelComment] = useState<{ quote: string; left: number; top: number } | null>(null);
  const [selText, setSelText] = useState("");
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const chatBodyRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const chatId = status?.router.state.last_chat_id ?? "";
  const gatewayOffline = status?.gateway.alive === false;

  useEffect(() => {
    const el = composerRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(Math.max(el.scrollHeight, 42), 240)}px`;
  }, [draft]);

  function handleSelection() {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed) return; // 空白点击不清空已打开的评论框
    const quote = sel.toString().trim();
    if (!quote) return;
    const anchor = sel.anchorNode;
    const element = anchor?.nodeType === Node.ELEMENT_NODE
      ? (anchor as Element)
      : anchor?.parentElement;
    const bubble = element?.closest(".bubble");
    if (!bubble) {
      setSelComment(null);
      return;
    }
    const rect = sel.getRangeAt(0).getBoundingClientRect();
    const width = 340;
    const height = 208;
    setSelComment({
      quote: quote.slice(0, 1200),
      left: Math.min(Math.max(rect.left, 8), window.innerWidth - width - 8),
      top: rect.bottom + height + 16 < window.innerHeight
        ? rect.bottom + 8
        : Math.max(8, rect.top - height - 8),
    });
    setSelText("");
  }

  async function copyMessage(key: string, fallback: string, msgEl: Element | null) {
    const bubble = msgEl?.querySelector(".bubble") as HTMLElement | null;
    const plain = (bubble?.innerText ?? fallback).replace(/\u00a0/g, " ").trim();
    if (!plain) return;
    try {
      await navigator.clipboard.writeText(plain);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = plain;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    }
    setCopiedKey(key);
    window.setTimeout(() => setCopiedKey((cur) => (cur === key ? null : cur)), 1500);
  }

  function startResize(e: ReactMouseEvent<HTMLDivElement>) {
    e.preventDefault();
    const parent = e.currentTarget.parentElement;
    if (!parent) return;
    const startX = e.clientX;
    const startRatio = previewRatio;
    const width = parent.getBoundingClientRect().width;
    document.body.classList.add("is-resizing");
    const onMove = (ev: MouseEvent) => {
      // previewRatio 是右侧文件栏占比；鼠标右移时应让分隔条右移、右侧栏收窄，
      // 所以比例要减小。之前的加号会把分隔条反向推左。
      const next = startRatio - (ev.clientX - startX) / width;
      setPreviewRatio(Math.min(0.7, Math.max(0.3, next)));
    };
    const onUp = () => {
      document.body.classList.remove("is-resizing");
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  }

  function addQuoteComment() {
    if (!selComment || !selText.trim()) return;
    setQuoteComments((prev) => [
      ...prev,
      {
        id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        quote: selComment.quote,
        text: selText.trim(),
      },
    ]);
    setSelComment(null);
    setSelText("");
    window.getSelection()?.removeAllRanges();
    composerRef.current?.focus();
  }

  function removeQuoteComment(id: string) {
    setQuoteComments((prev) => prev.filter((q) => q.id !== id));
  }

  function openFile(path: string) {
    if (/^https?:\/\//i.test(path)) {
      window.open(path, "_blank", "noopener,noreferrer");
    } else {
      setPreviews((prev) => (prev.includes(path) ? prev : [...prev, path]));
      setActivePreview(path);
    }
  }

  function closePreview(path: string) {
    setPreviews((prev) => {
      const next = prev.filter((item) => item !== path);
      setActivePreview((current) => (current === path ? next[next.length - 1] ?? null : current));
      return next;
    });
  }

  async function uploadFiles(files: FileList | File[] | null) {
    if (!files?.length || uploading) return;
    setUploading(true);
    setAttachError("");
    try {
      for (const file of Array.from(files).slice(0, 10)) {
        if (file.size > MAX_UPLOAD_BYTES) {
          throw new Error(`${file.name} 超过 25 MB`);
        }
        const data = await fileToDataUrl(file);
        const res = await client.uploadFile(file.name, data);
        if (!res.ok || !res.path) throw new Error(res.message || res.error || `上传 ${file.name} 失败`);
        const item: ChatAttachment = {
          id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
          name: res.name || file.name,
          path: res.path,
          source: "upload",
          size: res.size ?? file.size,
        };
        setAttachments((prev) => [...prev, item].slice(0, 10));
      }
    } catch (err) {
      setAttachError(err instanceof Error ? err.message : String(err));
    } finally {
      setUploading(false);
    }
  }

  async function attachLocalPath(path: string): Promise<boolean> {
    setAttachError("");
    try {
      const res = await client.localFile(path);
      if (!res.ok || !res.path) throw new Error(res.message || res.error || "本地文件不存在");
      const item: ChatAttachment = {
        id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        name: res.name || fileName(res.path),
        path: res.path,
        source: "local",
        size: res.size,
      };
      setAttachments((prev) => [...prev, item].slice(0, 10));
      return true;
    } catch (err) {
      setAttachError(err instanceof Error ? err.message : String(err));
      return false;
    }
  }

  function handlePaste(e: ReactClipboardEvent<HTMLTextAreaElement>) {
    const files = Array.from(e.clipboardData?.files ?? []);
    const pastedText = e.clipboardData?.getData("text/plain") || "";
    const localPath = localPathFromPaste(pastedText);
    if (localPath) {
      e.preventDefault();
      void attachLocalPath(localPath);
      return;
    }
    if (files.length > 0) {
      e.preventDefault();
      void uploadFiles(files);
    }
  }

  function handleDrop(e: ReactDragEvent<HTMLTextAreaElement>) {
    if (!e.dataTransfer.files.length) return;
    e.preventDefault();
    void uploadFiles(e.dataTransfer.files);
  }

  async function send() {
    const text = draft.trim();
    const hasAttachments = attachments.length > 0;
    if ((!text && !hasAttachments && quoteComments.length === 0) || sending || uploading) return;
    if (gatewayOffline) {
      setSendError("gateway 离线，先启动 gateway 再发送");
      return;
    }
    setSending(true);
    setSendError("");
    setSendInfo("");
    const quoteBlock = composeQuotes(quoteComments);
    const finalText = [quoteBlock, text].filter(Boolean).join("\n\n")
      || (hasAttachments ? "请查看附件。" : "");
    try {
      const res = await client.sendMessage(finalText, undefined, attachments.map((item) => item.path));
      if (!res.ok) {
        setSendError(res.message || res.error || "发送失败");
        return;
      }
      if (res.event && res.entry_id) {
        setSeed((prev) => [
          ...prev,
          { stream: "router", entry_id: res.entry_id!, event: res.event! },
        ]);
      }
      setDraft("");
      setAttachments([]);
      setQuoteComments([]);
      setAttachError("");
      if (res.echo && !res.echo.ok) {
        setSendError(`消息已进入处理队列，但手机飞书同步失败：${res.echo.error ?? "未知错误"}`);
      } else {
        setSendInfo(`已发送${hasAttachments ? `（${attachments.length} 个附件）` : ""}；手机飞书会收到【网页】镜像`);
      }
    } catch (err) {
      setSendError(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
    }
  }

  useEffect(() => {
    let alive = true;
    Promise.all([client.events("router", 100), client.events("outbox", 50)])
      .then(([r, o]) => {
        if (!alive) return;
        const items: StreamEvent[] = [
          ...r.items.map((i) => ({ stream: "router" as const, entry_id: i.entry_id, event: i.event })),
          ...o.items.map((i) => ({ stream: "outbox" as const, entry_id: i.entry_id, event: i.event })),
        ];
        setSeed(items);
      })
      .catch(() => undefined);
    return () => { alive = false; };
  }, []);

  const all = useMemo(() => {
    const map = new Map<string, StreamEvent>();
    for (const e of [...seed, ...events]) map.set(`${e.stream}:${e.entry_id}`, e);
    return [...map.values()].sort((a, b) => a.event.ts.localeCompare(b.event.ts));
  }, [seed, events]);

  const chat = useMemo(() => all.map(toChat).filter((m): m is ChatMsg => m !== null), [all]);

  useEffect(() => {
    // 只滚聊天面板内部，避免 scrollIntoView 连带滚动外层容器
    const el = chatBodyRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [chat.length]);

  return (
    <div className="overview">
      <div
        className={`overview-row ${preview ? "with-preview" : ""}`}
        style={preview ? { gridTemplateColumns: `minmax(0, ${1 - previewRatio}fr) 8px minmax(0, ${previewRatio}fr)` } : undefined}
      >
        <div className="chat-panel">
          <div className="panel-box">
            <div className="panel-head">
              对话（网页 ↔ 飞书）
              <span className="badge green">可发送</span>
              <span className="spacer" />
              <span className="dim small mono">{chatId ? `chat ${chatId.slice(-8)}` : "未绑定会话"}</span>
            </div>
            <div
              className="panel-body"
              ref={chatBodyRef}
              onMouseUp={handleSelection}
              onScroll={() => setSelComment(null)}
            >
              {chat.length === 0 && <div className="empty">暂无对话记录</div>}
              {chat.map((m) => (
                <div className={`chat-msg ${m.role}`} key={m.key} data-msg-key={m.key}>
                  <div className="meta">
                    {m.role === "user" ? "用户" : "助理"} · {m.via} · {fmtTime(m.ts)}
                  </div>
                  <div className={`bubble ${m.role === "assistant" ? "markdown" : ""}`}>
                    {m.role === "assistant" ? <MarkdownBody text={m.text} /> : m.text}
                  </div>
                  {m.role === "assistant" && (
                    <div className="msg-actions">
                      <button
                        type="button"
                        className="msg-action-btn"
                        title={copiedKey === m.key ? "已复制" : "复制回复正文"}
                        onClick={(e) => void copyMessage(m.key, m.text, e.currentTarget.closest(".chat-msg"))}
                      >
                        {copiedKey === m.key ? (
                          <>
                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                              <path d="M20 6 9 17l-5-5" />
                            </svg>
                            已复制
                          </>
                        ) : (
                          <>
                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                              <rect x="9" y="9" width="11" height="11" rx="2" />
                              <path d="M5 15V5a2 2 0 0 1 2-2h10" />
                            </svg>
                            复制
                          </>
                        )}
                      </button>
                    </div>
                  )}
                  {m.files.length > 0 && (
                    <div className="file-list">
                      {m.files.map((f) =>
                        fileKind(f) === "image" ? (
                          <button type="button" className="file-thumb" key={f} title={f} onClick={() => openFile(f)}>
                            <img src={fileUrl(f)} alt={fileName(f)} />
                          </button>
                        ) : (
                          <button type="button" className="file-chip" key={f} title={f} onClick={() => openFile(f)}>
                            📄 {fileName(f)}
                          </button>
                        ),
                      )}
                    </div>
                  )}
                </div>
              ))}
            </div>
            {quoteComments.length > 0 && (
              <div className="composer-quotes">
                {quoteComments.map((q) => (
                  <div className="quote-chip" key={q.id} title={q.quote}>
                    <div className="quote-chip-head">
                      <span className="quote-chip-badge">引用评论</span>
                      <button
                        type="button"
                        className="attach-remove"
                        title="移除这条引用评论"
                        onClick={() => removeQuoteComment(q.id)}
                      >
                        ×
                      </button>
                    </div>
                    <div className="quote-chip-source">{q.quote}</div>
                    <div className="quote-chip-text">{q.text}</div>
                  </div>
                ))}
              </div>
            )}
            {attachments.length > 0 && (
              <div className="composer-attachments">
                {attachments.map((item) => (
                  <span className={`attach-chip ${item.source}`} key={item.id} title={item.path}>
                    <span className="attach-source">{item.source === "upload" ? "上传" : "本地"}</span>
                    <span className="attach-name">{item.name}</span>
                    <button
                      type="button"
                      className="attach-remove"
                      title="移除附件"
                      onClick={() => setAttachments((prev) => prev.filter((a) => a.id !== item.id))}
                    >
                      ×
                    </button>
                  </span>
                ))}
              </div>
            )}
            <form
              className="composer"
              onSubmit={(e) => {
                e.preventDefault();
                void send();
              }}
            >
              <textarea
                ref={composerRef}
                value={draft}
                rows={1}
                placeholder={gatewayOffline
                  ? "gateway 离线，先启动 gateway…"
                  : "输入消息；选中消息或右侧预览里的文字可加引用评论；可直接粘贴文件或 @D:\\项目\\文件.md 路径…"}
                onChange={(e) => setDraft(e.target.value)}
                onPaste={handlePaste}
                onDrop={handleDrop}
                onDragOver={(e) => e.preventDefault()}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    void send();
                  }
                }}
                disabled={sending}
              />
              <button
                type="submit"
                className="btn primary"
                disabled={sending || uploading || (!draft.trim() && attachments.length === 0 && quoteComments.length === 0) || gatewayOffline}
              >
                {sending ? "发送中…" : "发送"}
              </button>
            </form>
            {attachError && <div className="composer-error">{attachError}</div>}
            {sendError && <div className="composer-error">{sendError}</div>}
            {!sendError && sendInfo && <div className="composer-info">{sendInfo}</div>}
            <div className="composer-hint">
              {uploading ? "正在上传附件…" : "直接粘贴资源管理器里的文件，或粘贴 @D:\\...\\file.md 路径；选中对话文字可直接添加引用评论。"}
            </div>
          </div>
        </div>
        {preview && (
          <>
            <div className="split-handle" role="separator" aria-orientation="vertical" onMouseDown={startResize} title="左右拖动调整宽度" />
            <FilePreview
              paths={previews}
              active={preview}
              onSelect={setActivePreview}
              onClose={closePreview}
            />
          </>
        )}
      </div>
      {selComment && (
        <div
          className="quote-popover"
          style={{ left: selComment.left, top: selComment.top }}
          onMouseDown={(e) => e.stopPropagation()}
        >
          <div className="quote-popover-quote">{selComment.quote}</div>
          <textarea
            autoFocus
            rows={2}
            value={selText}
            placeholder="针对这段文字写评论…"
            onChange={(e) => setSelText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                setSelComment(null);
                setSelText("");
              } else if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                addQuoteComment();
              }
            }}
          />
          <div className="quote-popover-actions">
            <button
              type="button"
              className="btn"
              onClick={() => {
                setSelComment(null);
                setSelText("");
              }}
            >
              取消
            </button>
            <button
              type="button"
              className="btn primary"
              disabled={!selText.trim()}
              onClick={addQuoteComment}
            >
              确定
            </button>
          </div>
        </div>
      )}
    </div>
  );
}