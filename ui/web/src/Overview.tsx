import { useEffect, useMemo, useRef, useState } from "react";
import type {
  ClipboardEvent as ReactClipboardEvent,
  DragEvent as ReactDragEvent,
  MouseEvent as ReactMouseEvent,
} from "react";
import DOMPurify from "dompurify";
import { marked } from "marked";
import type { StatusSnapshot, StreamEvent } from "@personal-assistant/client";
import { client, extractFileRefs, fileName, fileKind, fileUrl, fmtTime, userText } from "./lib.js";
import FilePreview from "./FilePreview.js";

interface ChatMsg { key: string; role: "user" | "assistant"; text: string; ts: string; via: string; files: string[] }

interface ChatComment { id: string; quote: string; text: string; ts: number }
interface ChatAttachment { id: string; name: string; path: string; source: "upload" | "local"; size?: number }

const COMMENT_STORAGE_KEY = "personal-agent-comments-v1";
const MAX_UPLOAD_BYTES = 25 * 1024 * 1024;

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

function loadComments(): Record<string, ChatComment[]> {
  try {
    const raw = localStorage.getItem(COMMENT_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as Record<string, ChatComment[]>;
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function payloadFiles(p: Record<string, unknown>, text: string): string[] {
  const listed = [
    ...(Array.isArray(p.products) ? p.products : []),
    ...(Array.isArray(p.attachments) ? p.attachments : []),
  ].map((v) => String(v)).filter(Boolean);
  return [...new Set([...listed, ...extractFileRefs(text)])];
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
      via: p.channel === "web" ? "网页" : "飞书",
      files: payloadFiles(p, text),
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
      via: "飞书",
      files: payloadFiles(p, text),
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
  const [comments, setComments] = useState<Record<string, ChatComment[]>>(loadComments);
  const [selection, setSelection] = useState<{ x: number; y: number; left: number; top: number; bottom: number; key: string; quote: string } | null>(null);
  const [commentDraft, setCommentDraft] = useState<{ key: string; quote: string; left: number; top: number; bottom: number } | null>(null);
  const [commentText, setCommentText] = useState("");
  const [commentSending, setCommentSending] = useState(false);
  const chatBodyRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const chatId = status?.router.state.last_chat_id ?? "";
  const gatewayOffline = status?.gateway.alive === false;

  useEffect(() => {
    try {
      localStorage.setItem(COMMENT_STORAGE_KEY, JSON.stringify(comments));
    } catch {
      // localStorage 不可用时只保留当前会话内评论
    }
  }, [comments]);

  useEffect(() => {
    const el = composerRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(Math.max(el.scrollHeight, 42), 240)}px`;
  }, [draft]);

  function handleSelection() {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed) {
      setSelection(null);
      return;
    }
    const quote = sel.toString().trim();
    if (!quote) return;
    const anchor = sel.anchorNode;
    const element = anchor?.nodeType === Node.ELEMENT_NODE
      ? (anchor as Element)
      : anchor?.parentElement;
    const bubble = element?.closest(".bubble");
    const message = bubble?.closest("[data-msg-key]");
    const key = message?.getAttribute("data-msg-key");
    if (!bubble || !key) {
      setSelection(null);
      return;
    }
    const rect = sel.getRangeAt(0).getBoundingClientRect();
    setSelection({
      x: Math.min(Math.max(rect.left + rect.width / 2, 70), window.innerWidth - 70),
      y: Math.min(rect.bottom + 8, window.innerHeight - 48),
      left: rect.left,
      top: rect.top,
      bottom: rect.bottom,
      key,
      quote: quote.slice(0, 1200),
    });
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
      const next = startRatio + (ev.clientX - startX) / width;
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

  function removeComment(key: string, id: string) {
    setComments((prev) => {
      const next = { ...prev, [key]: (prev[key] ?? []).filter((c) => c.id !== id) };
      if (!next[key].length) delete next[key];
      return next;
    });
  }

  function saveComment(sendToAssistant: boolean) {
    if (!commentDraft || !commentText.trim() || commentSending) return;
    const item: ChatComment = {
      id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      quote: commentDraft.quote,
      text: commentText.trim(),
      ts: Date.now(),
    };
    setComments((prev) => ({ ...prev, [commentDraft.key]: [...(prev[commentDraft.key] ?? []), item] }));
    const commentTextToSend = commentText.trim();
    const quoteToSend = commentDraft.quote;
    setCommentDraft(null);
    setCommentText("");
    if (!sendToAssistant) return;
    if (gatewayOffline) {
      setSendError("gateway 离线，评论已保存但未发送给助理");
      return;
    }
    setCommentSending(true);
    const quoted = quoteToSend.split("\n").map((line) => `> ${line}`).join("\n");
    client.sendMessage(`【评论】\n${quoted}\n\n${commentTextToSend}`)
      .then((res) => {
        if (!res.ok) setSendError(res.message || res.error || "评论发送失败");
        else if (res.echo && !res.echo.ok) setSendError(`评论已保存，但手机飞书同步失败：${res.echo.error ?? "未知错误"}`);
        else setSendInfo("评论已保存并发送给助理");
      })
      .catch((err) => setSendError(err instanceof Error ? err.message : String(err)))
      .finally(() => setCommentSending(false));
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
    if ((!text && attachments.length === 0) || sending || uploading) return;
    if (gatewayOffline) {
      setSendError("gateway 离线，先启动 gateway 再发送");
      return;
    }
    setSending(true);
    setSendError("");
    setSendInfo("");
    const finalText = text || "请查看附件。";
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
      setAttachError("");
      if (res.echo && !res.echo.ok) {
        setSendError(`消息已进入处理队列，但手机飞书同步失败：${res.echo.error ?? "未知错误"}`);
      } else {
        setSendInfo(`已发送${attachments.length ? `（${attachments.length} 个附件）` : ""}；手机飞书会收到【网页】镜像`);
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
              onScroll={() => setSelection(null)}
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
                  {(comments[m.key] ?? []).length > 0 && (
                    <div className="comment-list">
                      {comments[m.key].map((c) => (
                        <div className="comment-item" key={c.id}>
                          <blockquote>{c.quote}</blockquote>
                          <div className="comment-text">{c.text}</div>
                          <button type="button" className="comment-del" onClick={() => removeComment(m.key, c.id)}>删除</button>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              ))}
            </div>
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
                  : "输入消息；可直接粘贴文件或 @D:\\项目\\文件.md 路径；Enter 发送，Shift+Enter 换行…"}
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
                disabled={sending || uploading || (!draft.trim() && attachments.length === 0) || gatewayOffline}
              >
                {sending ? "发送中…" : "发送"}
              </button>
            </form>
            {attachError && <div className="composer-error">{attachError}</div>}
            {sendError && <div className="composer-error">{sendError}</div>}
            {!sendError && sendInfo && <div className="composer-info">{sendInfo}</div>}
            <div className="composer-hint">
              {uploading ? "正在上传附件…" : "直接粘贴资源管理器里的文件，或粘贴 @D:\\...\\file.md 路径；发送后同步到飞书。"}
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
      {selection && (
        <button
          type="button"
          className="selection-comment-btn"
          style={{ left: selection.x, top: selection.y }}
          onMouseDown={(e) => e.preventDefault()}
          onClick={() => {
            setCommentDraft({
              key: selection.key,
              quote: selection.quote,
              left: selection.left,
              top: selection.top,
              bottom: selection.bottom,
            });
            setCommentText("");
            setSelection(null);
            window.getSelection()?.removeAllRanges();
          }}
        >
          评论选中文本
        </button>
      )}
      {commentDraft && (
        <div
          className="comment-editor"
          style={{
            left: Math.max(8, Math.min(commentDraft.left, window.innerWidth - 380)),
            top: commentDraft.bottom + 248 < window.innerHeight
              ? commentDraft.bottom + 8
              : Math.max(8, commentDraft.top - 248),
          }}
        >
          <div className="comment-editor-head">评论选中文本</div>
          <blockquote>{commentDraft.quote}</blockquote>
          <textarea
            autoFocus
            rows={3}
            value={commentText}
            placeholder="写下你的评论…"
            onChange={(e) => setCommentText(e.target.value)}
          />
          <div className="comment-editor-actions">
            <button
              type="button"
              className="btn"
              onClick={() => {
                setCommentDraft(null);
                setCommentText("");
              }}
            >
              取消
            </button>
            <button
              type="button"
              className="btn"
              disabled={!commentText.trim() || commentSending}
              onClick={() => saveComment(false)}
            >
              保存
            </button>
            <button
              type="button"
              className="btn primary"
              disabled={!commentText.trim() || commentSending}
              onClick={() => saveComment(true)}
            >
              {commentSending ? "发送中…" : "保存并发给助理"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}