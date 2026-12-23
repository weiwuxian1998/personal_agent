import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  ClipboardEvent as ReactClipboardEvent,
  DragEvent as ReactDragEvent,
  MouseEvent as ReactMouseEvent,
} from "react";
import DOMPurify from "dompurify";
import { marked } from "marked";
import type { SessionItem, StatusSnapshot, StreamEvent } from "@personal-assistant/client";
import { client, compactPath, FILE_BROWSER_REF, fileName, fmtTime, normalizePathKey, SESSION_STATUS_LABEL, shortId, userText } from "./lib.js";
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
  const [panelRefs, setPanelRefs] = useState<string[]>([]);
  const [activeRef, setActiveRef] = useState<string | null>(null);
  // 文件浏览器页签的位置：空串表示默认目录（workspace_root），seq 用于重复「定位」时强制重载
  const [browserPath, setBrowserPath] = useState("");
  const [browserSeq, setBrowserSeq] = useState(0);
  const preview = activeRef;
  const [previewRatio, setPreviewRatio] = useState(0.5);
  const [quoteComments, setQuoteComments] = useState<QuoteComment[]>([]);
  const [selComment, setSelComment] = useState<
    { quote: string; left: number; top: number; source?: QuoteSource; editId?: string } | null
  >(null);
  const [selText, setSelText] = useState("");
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [flashKey, setFlashKey] = useState<string | null>(null);
  const [backKey, setBackKey] = useState<string | null>(null);
  const [hoverKey, setHoverKey] = useState<string | null>(null);
  const [sessions, setSessions] = useState<SessionItem[]>([]);
  const flashTimer = useRef<number | null>(null);
  const backTimer = useRef<number | null>(null);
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

  /**
   * 选中文字本身不弹任何东西，只留原生选区高亮；在有选区时右键才直接打开评论浮层。
   * 没有选区、或选区不在消息气泡里，就放行浏览器默认菜单。
   */
  function handleContextMenu(e: ReactMouseEvent<HTMLDivElement>) {
    const sel = window.getSelection();
    const quote = sel?.toString().replace(/\u00a0/g, " ").trim() ?? "";
    if (!sel || sel.isCollapsed || sel.rangeCount === 0 || !quote) return;
    const anchor = sel.anchorNode;
    const element = anchor?.nodeType === Node.ELEMENT_NODE
      ? (anchor as Element)
      : anchor?.parentElement;
    if (!element?.closest(".bubble")) return;
    e.preventDefault();
    setSelComment({ quote: clampQuote(quote), ...popoverPos(sel.getRangeAt(0).getBoundingClientRect()) });
    setSelText("");
  }

  /**
   * 助理复制渲染后的正文；用户消息没有 markdown，直接复制原文。
   *
   * 只能读挂载在文档里的节点 innerText：脱离文档的 clone 会按 textContent 处理，
   * 段落/列表项/表格单元格之间不保留分隔符。这里把剔除后的 clone 放进屏外容器
   * 挂载一次，读完立即移除，既拿到渲染文本又不闪动真实气泡。
   */
  async function copyMessage(key: string, msg: ChatMsg, msgEl: Element | null) {
    const bubble = msgEl?.querySelector(".bubble") as HTMLElement | null;
    let raw = msg.text;
    if (msg.role === "assistant" && bubble) {
      const clone = bubble.cloneNode(true) as HTMLElement;
      // worker 入口与顶部引用块不属于回复正文，复制前一并摘掉
      clone.querySelectorAll("[data-copy-skip], .quote-ref").forEach((node) => node.remove());
      const host = document.createElement("div");
      host.className = "chat-msg assistant copy-host";
      host.style.cssText = "position:absolute;left:-10000px;top:0;width:900px;pointer-events:none;";
      host.appendChild(clone);
      document.body.appendChild(host);
      try {
        raw = clone.innerText;
      } finally {
        host.remove();
      }
    }
    const plain = raw.replace(/\u00a0/g, " ").trim();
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

  /** 只滚聊天面板内部，避免 scrollIntoView 连带滚动外层容器；目标尽量居中。 */
  function scrollToMsg(key: string) {
    const body = chatBodyRef.current;
    if (!body) return;
    const el = Array.from(body.querySelectorAll<HTMLElement>("[data-msg-key]"))
      .find((node) => node.dataset.msgKey === key);
    if (!el) return;
    const delta = el.getBoundingClientRect().top - body.getBoundingClientRect().top;
    const top = body.scrollTop + delta - Math.max(0, (body.clientHeight - el.offsetHeight) / 2);
    body.scrollTo({ top: Math.max(0, top), behavior: "smooth" });
  }

  /** 目标消息短暂高亮：先清空再下一帧置位，连点同一条也能重放动画。 */
  function flashMsg(key: string) {
    if (flashTimer.current) window.clearTimeout(flashTimer.current);
    setFlashKey(null);
    window.requestAnimationFrame(() => {
      setFlashKey(key);
      flashTimer.current = window.setTimeout(() => setFlashKey(null), FLASH_MS);
    });
  }

  /** 点回复左侧的引用标记：跳到被回应的用户消息，并留一个返回原处的入口。 */
  function jumpToQuote(targetKey: string, originKey: string) {
    scrollToMsg(targetKey);
    flashMsg(targetKey);
    setBackKey(originKey);
    if (backTimer.current) window.clearTimeout(backTimer.current);
    backTimer.current = window.setTimeout(() => setBackKey(null), BACK_HINT_MS);
  }

  function jumpBack() {
    const origin = backKey;
    if (!origin) return;
    if (backTimer.current) window.clearTimeout(backTimer.current);
    setBackKey(null);
    scrollToMsg(origin);
    flashMsg(origin);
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
    const editId = selComment.editId;
    if (editId) {
      setQuoteComments((prev) => prev.map((q) => (q.id === editId ? { ...q, text: selText.trim() } : q)));
    } else {
      setQuoteComments((prev) => [
        ...prev,
        {
          id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
          quote: selComment.quote,
          text: selText.trim(),
          source: selComment.source,
        },
      ]);
    }
    setSelComment(null);
    setSelText("");
    window.getSelection()?.removeAllRanges();
    composerRef.current?.focus();
  }

  /** 点击已添加的引用评论 → 在同一个浮层里重新编辑文字（保存时原地更新）。 */
  function editQuoteComment(q: QuoteComment, el: Element) {
    setSelComment({
      quote: q.quote,
      editId: q.id,
      ...popoverPos(el.getBoundingClientRect()),
      source: q.source,
    });
    setSelText(q.text);
  }

  /** 文件预览里选中文字：打开同一个评论浮层，并把路径/行号一并带进引用。 */
  function handleFileQuote(item: FileQuote) {
    setSelComment({
      quote: clampQuote(item.quote),
      ...popoverPos(item.rect),
      source: { path: item.path, startLine: item.startLine, endLine: item.endLine },
    });
    setSelText("");
  }

  function removeQuoteComment(id: string) {
    setQuoteComments((prev) => prev.filter((q) => q.id !== id));
  }

  /** 右侧面板开一个页签：文件路径与 worker 会话 id 共用同一份列表与激活态。 */
  function openPanel(ref: string) {
    setPanelRefs((prev) => (prev.includes(ref) ? prev : [...prev, ref]));
    setActiveRef(ref);
  }

  function openFile(path: string) {
    if (/^https?:\/\//i.test(path)) {
      window.open(path, "_blank", "noopener,noreferrer");
    } else {
      openPanel(path);
    }
  }

  /**
   * 跳到最近一次带出该文件的对话消息：
   * 先在当前已加载的对话里找；找不到再用 /api/files/context 搜 router/outbox 尾部历史，
   * 把命中的旧事件补进 seed 后滚动并高亮。
   */
  async function jumpToFileContext(path: string) {
    const hit = latestFileMessage.get(normalizePathKey(path));
    if (hit) {
      scrollToMsg(hit.key);
      flashMsg(hit.key);
      return;
    }
    try {
      const res = await client.fileContext(path);
      if (!res.ok) throw new Error(res.message || res.error || "查询失败");
      if (!res.found || !res.event || !res.entry_id || !res.stream) {
        window.alert("最近的事件记录里没有找到带出这个文件的对话。");
        return;
      }
      const stream = res.stream;
      const entryId = res.entry_id;
      const composite = `${stream}:${entryId}`;
      setSeed((prev) => (
        prev.some((e) => `${e.stream}:${e.entry_id}` === composite)
          ? prev
          : [...prev, { stream, entry_id: entryId, event: res.event! }]
      ));
      const msgKey = stream === "router" ? `r:${entryId}` : `o:${entryId}`;
      // 等 React 把补入的历史消息渲染出来后再滚动/高亮
      window.setTimeout(() => {
        scrollToMsg(msgKey);
        flashMsg(msgKey);
      }, 80);
    } catch (err) {
      window.alert(err instanceof Error ? err.message : String(err));
    }
  }

  /** 打开文件浏览器；给了 path（文件或目录）时定位过去（文件会高亮并列出所在目录）。 */
  function openBrowser(path?: string) {
    if (path !== undefined) {
      setBrowserPath(path);
      setBrowserSeq((n) => n + 1);
    }
    openPanel(FILE_BROWSER_REF);
  }

  /** 在系统资源管理器中显示文件（选中）或目录，方便直接复制文件。 */
  async function revealInExplorer(path: string) {
    try {
      const res = await client.reveal(path);
      if (!res.ok) window.alert(res.message || res.error || "无法打开资源管理器");
    } catch (err) {
      window.alert(err instanceof Error ? err.message : String(err));
    }
  }

  function closePanel(ref: string) {
    setSelComment(null);
    setPanelRefs((prev) => {
      const next = prev.filter((item) => item !== ref);
      setActiveRef((current) => (current === ref ? next[next.length - 1] ?? null : current));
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

  /**
   * trace_id 关联：回复的 trace 与触发它的用户消息相同（reply_to 是飞书原生引用，不用）。
   * 同一批多条回复共用一条 trace，都指向这批里最后一条用户消息（与 ReplyUser 的默认引用一致）。
   */
  const traceIndex = useMemo(() => {
    const lastUserOfTrace = new Map<string, ChatMsg>();
    for (const m of chat) {
      if (m.role === "user" && m.trace) lastUserOfTrace.set(m.trace, m);
    }
    const refOf = new Map<string, ChatMsg>();
    const repliesOf = new Map<string, string[]>();
    for (const m of chat) {
      if (m.role !== "assistant" || !m.trace) continue;
      const target = lastUserOfTrace.get(m.trace);
      if (!target) continue;
      refOf.set(m.key, target);
      repliesOf.set(target.key, [...(repliesOf.get(target.key) ?? []), m.key]);
    }
    return { refOf, repliesOf };
  }, [chat]);

  /** 每个文件最近一次出现的对话消息（用户附件或助理回复的 products）。 */
  const latestFileMessage = useMemo(() => {
    const map = new Map<string, ChatMsg>();
    for (const m of chat) {
      for (const f of m.files) map.set(normalizePathKey(f.path), m);
    }
    return map;
  }, [chat]);

  /** 悬停某条用户消息时，同时点亮回应它的全部回复。 */
  const relatedKeys = useMemo(
    () => new Set(hoverKey ? traceIndex.repliesOf.get(hoverKey) ?? [] : []),
    [hoverKey, traceIndex],
  );

  /** 会话快照：worker 入口的标题/状态以 /api/sessions 为准（与 Workers 页同一份数据）。 */
  const loadSessions = useCallback(() => {
    client.sessions({ limit: 200 })
      .then((r) => setSessions(r.items))
      .catch(() => undefined);
  }, []);

  useEffect(() => { loadSessions(); }, [loadSessions]);

  // 有新回复落地就再拉一次：派发当轮会话行已入库，不必等 worker 自己回报
  useEffect(() => {
    if (chat.length === 0) return;
    const t = window.setTimeout(loadSessions, 900);
    return () => window.clearTimeout(t);
  }, [chat.length, loadSessions]);

  /**
   * 派发的 worker 按 trace_id 归到触发它的那一轮：回复与 worker 事件共用同一条 trace。
   * 会话行的 trace 来自 task.json（/api/sessions 的 trace_id）；拿不到（老 adapter、
   * 或 task.json 缺失）时退回用 worker_result/worker_message/worker_notice 事件认领。
   */
  const workersByTrace = useMemo(() => {
    const fromEvents = new Map<string, WorkerRef & { trace: string }>();
    for (const e of all) {
      const p = e.event.payload as Record<string, unknown>;
      const taskId = String(p.task_id ?? "");
      if (!taskId) continue;
      const id = taskId.startsWith("worker:") ? taskId : `worker:${taskId}`;
      const prev = fromEvents.get(id);
      fromEvents.set(id, {
        id,
        trace: e.event.trace_id,
        title: String(p.title ?? prev?.title ?? ""),
        status: String(p.status ?? prev?.status ?? "running"),
        ts: prev?.ts ?? e.event.ts,
        resumed: typeof p.resumed === "boolean" ? p.resumed : prev?.resumed,
      });
    }
    const out = new Map<string, WorkerRef[]>();
    const push = (trace: string, ref: WorkerRef) => {
      if (!trace) return;
      out.set(trace, [...(out.get(trace) ?? []), ref]);
    };
    const rows = new Map<string, SessionItem>();
    for (const s of sessions) if (s.id.startsWith("worker:")) rows.set(s.id, s);

    // 1) 会话行自带 trace：最准，派发当轮就能显示
    const claimed = new Set<string>();
    for (const [id, s] of rows) {
      if (!s.trace_id) continue;
      claimed.add(id);
      push(s.trace_id, {
        id,
        title: s.title || fromEvents.get(id)?.title || shortId(id),
        status: s.status || "idle",
        ts: s.created_at || "",
        resumed: fromEvents.get(id)?.resumed,
      });
    }
    // 2) 没有 trace 的会话行、以及只在事件里出现过的 worker：trace 从 worker 事件拿，
    //    标题/状态仍优先用会话行（老 adapter 不返回 trace_id 时走这条）
    for (const [id, ev] of fromEvents) {
      if (claimed.has(id)) continue;
      const s = rows.get(id);
      push(ev.trace, {
        id,
        title: s?.title || ev.title || shortId(id),
        status: s?.status || ev.status,
        ts: s?.created_at || ev.ts,
        resumed: ev.resumed,
      });
    }
    for (const list of out.values()) list.sort((a, b) => a.ts.localeCompare(b.ts));
    return out;
  }, [all, sessions]);

  /** 右侧页签标题：worker 页签显示会话标题（拿不到时由 FilePreview 退回短 id）。 */
  const workerTitles = useMemo(() => {
    const map: Record<string, string> = {};
    for (const s of sessions) {
      if (s.id.startsWith("worker:") && s.title) map[s.id] = s.title;
    }
    return map;
  }, [sessions]);

  /** 同一 trace 可能有多条回复（派发一次、worker 回报后再补一句）；入口只挂在最后一条上。 */
  const lastReplyOfTrace = useMemo(() => {
    const map = new Map<string, string>();
    for (const m of chat) {
      if (m.role === "assistant" && m.trace) map.set(m.trace, m.key);
    }
    return map;
  }, [chat]);

  const workerLive = useMemo(
    () => [...workersByTrace.values()].some((list) => list.some((w) => LIVE_STATUS.has(w.status))),
    [workersByTrace],
  );

  // 只在真的还有 worker 在跑时轮询，跑完就停
  useEffect(() => {
    if (!workerLive) return;
    const t = window.setInterval(loadSessions, 8000);
    return () => window.clearInterval(t);
  }, [workerLive, loadSessions]);

  useEffect(() => () => {
    if (flashTimer.current) window.clearTimeout(flashTimer.current);
    if (backTimer.current) window.clearTimeout(backTimer.current);
  }, []);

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
              <button
                type="button"
                className="head-btn"
                title="打开文件浏览器"
                onClick={() => openBrowser()}
              >
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M3 7.5A1.5 1.5 0 0 1 4.5 6h5l2 2H19.5A1.5 1.5 0 0 1 21 9.5v9A1.5 1.5 0 0 1 19.5 20h-15A1.5 1.5 0 0 1 3 18.5z" />
                </svg>
                文件浏览器
              </button>
              <span className="dim small mono">{chatId ? `chat ${chatId.slice(-8)}` : "未绑定会话"}</span>
            </div>
            <div
              className="panel-body"
              ref={chatBodyRef}
              onContextMenu={handleContextMenu}
              onScroll={() => setSelComment(null)}
            >
              {chat.length === 0 && <div className="empty">暂无对话记录</div>}
              {chat.map((m) => {
                const quoted = m.role === "assistant" ? traceIndex.refOf.get(m.key) : undefined;
                const quotedText = quoted ? quoted.text.replace(/\s+/g, " ").trim() : "";
                return (
                  <div
                    className={`chat-msg ${m.role}${flashKey === m.key ? " flash" : ""}${relatedKeys.has(m.key) ? " related" : ""}`}
                    key={m.key}
                    data-msg-key={m.key}
                    onMouseEnter={m.role === "user" ? () => setHoverKey(m.key) : undefined}
                    onMouseLeave={m.role === "user" ? () => setHoverKey(null) : undefined}
                  >
                    <div className="meta">
                      {m.role === "user" ? "用户" : "助理"} · {m.via} · {fmtTime(m.ts)}
                    </div>
                    <div className={`bubble ${m.role === "assistant" ? "markdown" : ""}`}>
                      {quoted && quotedText && (
                        <button
                          type="button"
                          className="quote-ref"
                          onClick={() => jumpToQuote(quoted.key, m.key)}
                        >
                          <span className="quote-ref-text">{quotedText}</span>
                        </button>
                      )}
                      {m.role === "assistant" && m.trace && lastReplyOfTrace.get(m.trace) === m.key && (
                        <WorkerRefs workers={workersByTrace.get(m.trace) ?? []} onOpen={openPanel} />
                      )}
                      {m.role === "assistant" ? <MarkdownBody text={m.text} /> : m.text}
                    </div>
                    <div className="msg-actions">
                      <button
                        type="button"
                        className="msg-action-btn"
                        aria-label="复制"
                        title={copiedKey === m.key ? "已复制" : m.role === "assistant" ? "复制回复正文" : "复制这条消息"}
                        onClick={(e) => void copyMessage(m.key, m, e.currentTarget.closest(".chat-msg"))}
                      >
                        {copiedKey === m.key ? (
                          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                            <path d="M20 6 9 17l-5-5" />
                          </svg>
                        ) : (
                          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
                            <rect x="9" y="9" width="11" height="11" rx="2" />
                            <path d="M5 15V5a2 2 0 0 1 2-2h10" />
                          </svg>
                        )}
                      </button>
                    </div>
                    {m.files.length > 0 && (
                      <div className="file-list">
                        {m.files.map((f) => <FileCard key={f.path} file={f} onOpen={openFile} />)}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
            {quoteComments.length > 0 && (
              <div className="composer-quotes">
                {quoteComments.map((q) => (
                  <div
                    className="quote-chip"
                    key={q.id}
                    title={`${q.quote}\n\n点击修改评论`}
                    onClick={(e) => editQuoteComment(q, e.currentTarget)}
                  >
                    <div className="quote-chip-head">
                      <span className="quote-chip-badge">引用评论</span>
                      <span className="quote-chip-actions">
                        <span className="quote-chip-edit-hint" aria-hidden="true">✎</span>
                        <button
                          type="button"
                          className="attach-remove"
                          title="移除这条引用评论"
                          onClick={(e) => {
                            e.stopPropagation();
                            removeQuoteComment(q.id);
                          }}
                        >
                          ×
                        </button>
                      </span>
                    </div>
                    {q.source && (
                      <div className="quote-chip-loc" title={q.source.path}>
                        {fileName(q.source.path)}{locLabel(q.source)}
                      </div>
                    )}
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
          {backKey && (
            <button type="button" className="jump-back" onClick={jumpBack}>
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
                <path d="M12 19V5" />
                <path d="M6 11l6-6 6 6" />
              </svg>
              返回原处
            </button>
          )}
        </div>
        {preview && (
          <>
            <div className="split-handle" role="separator" aria-orientation="vertical" onMouseDown={startResize} title="左右拖动调整宽度" />
            <FilePreview
              refs={panelRefs}
              active={preview}
              workerTitles={workerTitles}
              browserTarget={{ path: browserPath, seq: browserSeq }}
              onSelect={setActiveRef}
              onClose={closePanel}
              onQuote={handleFileQuote}
              onQuoteClear={() => setSelComment(null)}
              onOpenFile={openFile}
              onReveal={openBrowser}
              onRevealInExplorer={revealInExplorer}
              onJumpToContext={jumpToFileContext}
              onOpenBrowser={() => openBrowser()}
              onBrowserNavigate={setBrowserPath}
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
            placeholder={selComment.editId ? "修改评论…" : "针对这段文字写评论…"}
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
              {selComment.editId ? "保存" : "确定"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}