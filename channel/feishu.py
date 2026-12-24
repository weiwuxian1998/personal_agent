"""飞书渠道实现（M-CHANNEL）。

职责边界（契约 §2 / §6.2）：
- 本文件只负责「收」与「发」：长连接收事件 → 解析成 `IncomingMessage` → 进程内去重
  → 交给 `on_message` 回调；`send_text` 调 OpenAPI 发消息：正文含结构化 markdown
  （列表 / 表格 / 代码块 / 链接 / 行内代码）时发 interactive 卡片，否则发纯文本。
- **不做** Redis XADD、LLM、数据库等业务动作：这些属于 gateway / router，回调必须毫秒级返回。

已在本机 lark-oapi==1.7.5 源码中核实的事实：
1. 长连接：`from lark_oapi.ws import Client`（顶层导出为 `lark.ws.Client`）；
   `client.start()` 阻塞当前线程直到进程结束。
2. 事件分发：长连接模式下 `EventDispatcherHandler.builder("", "")` 的两个参数必须为空字符串
   （WS 已做过加密与鉴权，不需要 encrypt_key / verification_token）。
3. ACK：SDK 同步调用回调，回调返回后才回 ACK；回调抛异常 → SDK 回 500 → 飞书重推。
   因此回调必须吞异常，且不能做耗时操作。
4. 发送：`client.im.v1.message.reply(ReplyMessageRequest)`（按 message_id 回复）或
   `client.im.v1.message.create(CreateMessageRequest)`（按 chat_id 发送），
   返回 `SendResult`，**永不抛异常给调用方**。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

from channel.base import Channel, MessageHandler
from contracts import IncomingMessage, SendResult

logger = logging.getLogger(__name__)

# 单条文本消息的保守上限（字符）。飞书文本内容过大时接口会报错，
# v1 取 4000 字符作为安全边际；超出部分按段落/换行/标点优先切成多条。
DEFAULT_MAX_TEXT_CHARS = 4000

# 进程内去重窗口：只防飞书 ACK 失败导致的重推；跨进程幂等仍由 gateway 的 Redis SETNX 负责。
DEFAULT_DEDUPE_TTL_S = 60.0

# 切分优先级：段落 > 换行 > 句末标点 > 逗号/顿号 > 空白 > 硬切
_BREAK_SEPARATORS = ("\n\n", "\n", "。", "；", "！", "？", "，", "、", " ", "\t")

# 发文件上限（2026-11 真实上传实测）：
# images 10 MiB 通过、10 MiB+1 报 234006；files 27,000,000 字节通过、27.5MB 起失败，取 25 MiB。
DEFAULT_IMAGE_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_FILE_MAX_BYTES = 25 * 1024 * 1024
IMAGE_SUFFIXES: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tif", ".tiff"}
)

# 卡片（interactive）发送参数（2026-12 官方文档核实）：
# - 卡片与富文本消息的请求体上限 30KB（「编辑消息」「更新应用发送的消息卡片」）；
# - 卡片 JSON 2.0 才支持 markdown 里的表格 / 代码块，客户端需 7.20+；
# - 一张卡片最多 200 个元素，这里只用 1 个 markdown 元素。
# 单条卡片正文按 6000 字符切：中文按 3 字节/字算约 18KB，留足 JSON 转义余量。
CARD_CHUNK_CHARS = 6000
CARD_MAX_BYTES = 28 * 1024

# 卡片存档有效期与飞书「卡片可更新有效期」对齐（14 天）；超过后回调更新也不会生效。
DEFAULT_CARD_TTL_S = 14 * 86400.0


def _to_int(value: Any, default: int = 0) -> int:
    """把飞书返回的毫秒时间戳（可能是字符串）安全地转成 int。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def split_text(text: str, *, limit: int = DEFAULT_MAX_TEXT_CHARS) -> list[str]:
    """把长文本切成若干段，保证 `"".join(结果) == 原文`（不丢字、不重复）。

    切点优先级：空行 → 换行 → 句末标点 → 逗号/顿号 → 空白 → 硬切。
    空文本返回 `[]`；长度不超过 `limit` 时原样返回单段。
    """
    if limit <= 0:
        raise ValueError("limit 必须为正整数")
    text = text or ""
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = limit
        for sep in _BREAK_SEPARATORS:
            idx = window.rfind(sep)
            if idx > 0:
                cut = idx + len(sep)
                break
        chunks.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        chunks.append(rest)
    return chunks


# ---------------------------------------------------------------- 卡片判定与构建
# 只用于「判断这段正文该走卡片还是纯文本」，匹配到的语法都是卡片 JSON 2.0 富文本
# 明确支持的（官方文档「富文本（Markdown）」）：标题 / 列表 / 引用 / 表格 / 代码块 /
# 链接 / 行内代码。代码块与表格在纯文本消息里几乎不可读，才需要卡片。
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_TABLE_SEP_RE = re.compile(r"^ *\|? *:?-{3,}:? *(?:\| *:?-{2,}:? *)*\|? *$")
_LIST_ITEM_RE = re.compile(r"^ {0,3}(?:[-*+]|\d{1,3}[.)]) +\S")
_HEADING_RE = re.compile(r"^ {0,3}#{1,6} +\S")
_QUOTE_RE = re.compile(r"^ {0,3}> +\S")
_MD_LINK_RE = re.compile(r"\[[^\]\n]{1,200}\]\(https?://[^)\s]{1,500}\)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]{1,120}`")
# 卡片富文本支持除 HTMLBlock 外的标准 markdown；这里只放行飞书文档列出的 HTML 标签，
# 其余 `<tag>` 视为卡片渲染不了的内容，整条降级为纯文本（`&lt;` 之类本来就不是标签）。
_RAW_HTML_RE = re.compile(
    r"</?(?!(?:at|font|text_tag|person|link|number_tag|local_datetime|hr|a)\b)"
    r"[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>"
)


def has_structured_markdown(text: str) -> bool:
    """正文里是否出现「纯文本看不了、卡片能渲染」的 markdown 结构。"""
    previous = ""
    for line in (text or "").splitlines():
        if _FENCE_RE.match(line):
            return True
        if _LIST_ITEM_RE.match(line) or _HEADING_RE.match(line) or _QUOTE_RE.match(line):
            return True
        if "|" in previous and _TABLE_SEP_RE.match(line):
            return True
        if _MD_LINK_RE.search(line) or _INLINE_CODE_RE.search(line):
            return True
        previous = line
    return False


def _fence_line_count(text: str) -> int:
    """代码围栏行数；为奇数说明这段文本里有「开了没关」的代码块。"""
    return sum(1 for line in (text or "").splitlines() if _FENCE_RE.match(line))


def has_unsupported_html(text: str) -> bool:
    """代码块之外是否出现卡片不支持的 HTML 标签（HTMLBlock 是唯一不支持的语法）。"""
    inside = False
    token = ""
    for line in (text or "").splitlines():
        matched = _FENCE_RE.match(line)
        if matched:
            marker = matched.group(1)[0]
            if not inside:
                inside, token = True, marker
            elif marker == token:
                inside = False
            continue
        if inside:
            continue
        if _RAW_HTML_RE.search(line):
            return True
    return False


def build_markdown_card(text: str) -> str:
    """把一段 markdown 包成卡片 JSON 2.0（单个富文本组件，宽版铺满）。

    `update_multi` 必须从一开始就为 true：后续用 `PATCH /im/v1/messages/:id`
    主动更新卡片时，要求更新前后两张卡都声明该字段（官方文档明确）。
    """
    card = {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "body": {"elements": [{"tag": "markdown", "content": text}]},
    }
    return json.dumps(card, ensure_ascii=False, separators=(",", ":"))


def plan_markdown_card(text: str) -> tuple[list[str], str]:
    """决定一段正文能否拆成若干张卡片；不能时返回 `([], 原因)` 供日志排查。

    返回原因（降级时写日志，便于区分「本来就不该用卡片」和「本该用但降级了」）：
    - `not_structured`：正文没有结构化 markdown，继续走纯文本（正常情况）；
    - `unsupported_html`：出现卡片渲染不了的 HTML 标签；
    - `unbalanced_code_fence`：切段后代码块被切开，硬塞会渲染成半截；
    - `card_too_large`：单张卡片请求体超过 30KB 限制。
    """
    if not has_structured_markdown(text):
        return [], "not_structured"
    if has_unsupported_html(text):
        return [], "unsupported_html"
    chunks = split_text(text, limit=CARD_CHUNK_CHARS)
    for chunk in chunks:
        if _fence_line_count(chunk) % 2:
            return [], "unbalanced_code_fence"
        if len(build_markdown_card(chunk).encode("utf-8")) > CARD_MAX_BYTES:
            return [], "card_too_large"
    return chunks, "ok"


def build_action_card(
    text: str,
    options: list[dict[str, str]],
    *,
    header_title: str = "",
) -> str:
    """构造「正文 + 一行按钮」的卡片 JSON 2.0。

    `options` 每项为 `{"label": 展示文案, "action": 动作标识}`；回传值固定写成
    `{"action": ..., "label": ...}`，回调侧靠 `label` 还原"你点了什么"。
    """
    columns: list[dict[str, Any]] = []
    for option in options:
        label = str(option.get("label") or option.get("action") or "").strip()
        action = str(option.get("action") or label).strip()
        if not label or not action:
            continue
        columns.append(
            {
                "tag": "column",
                "width": "auto",
                "elements": [
                    {
                        "tag": "button",
                        "type": "default",
                        "size": "medium",
                        "text": {"tag": "plain_text", "content": label},
                        "behaviors": [
                            {"type": "callback", "value": {"action": action, "label": label}}
                        ],
                    }
                ],
            }
        )
    if not columns:
        raise ValueError("options 不能为空（label/action 至少要有一项）")

    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "body": {
            "elements": [
                {"tag": "markdown", "content": text},
                {"tag": "column_set", "horizontal_spacing": "8px", "columns": columns},
            ]
        },
    }
    if header_title:
        card["header"] = {
            "title": {"tag": "plain_text", "content": header_title},
            "template": "blue",
        }
    return json.dumps(card, ensure_ascii=False, separators=(",", ":"))


def _iter_card_buttons(node: Any):
    """递归遍历卡片 JSON，产出所有按钮组件（按钮可能在 column_set / form 里）。"""
    if isinstance(node, dict):
        if node.get("tag") == "button":
            yield node
        for value in node.values():
            yield from _iter_card_buttons(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_card_buttons(item)


def _button_callback_value(button: dict[str, Any]) -> Any:
    for behavior in button.get("behaviors") or []:
        if isinstance(behavior, dict) and behavior.get("type") == "callback":
            return behavior.get("value")
    return None


def mark_card_decided(card_json: str, clicked_value: Any) -> Optional[str]:
    """返回「选中项保留、其余按钮 disabled」的新卡片 JSON；找不到匹配项时返回 None。

    这是回调响应用到的就地更新：飞书用响应里的卡片重渲染**同一条**消息，
    不会新增消息（官方文档：全量更新是"直接取代原卡片"）。
    """
    try:
        card = json.loads(card_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(card, dict):
        return None

    buttons = list(_iter_card_buttons(card))
    if not buttons:
        return None
    if not any(_button_callback_value(button) == clicked_value for button in buttons):
        return None

    for button in buttons:
        if _button_callback_value(button) == clicked_value:
            button.pop("disabled", None)   # 选中的那个保持可读状态
        else:
            button["disabled"] = True
    return json.dumps(card, ensure_ascii=False, separators=(",", ":"))


def action_digest(value: Any) -> str:
    """回传值的稳定摘要，用于「同一 message_id + 同一 value 只认一次」的业务幂等键。"""
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


class InMemoryCardStore:
    """按 `message_id` 存档卡片 JSON（进程内，带 TTL 与条数上限）。

    回调里拿不到原卡内容，只能靠发送时存档重建。gateway 会注入 Redis 版实现，
    让「发送进程」与「长连接进程」共享存档；这个内存实现用于控制台/自检。
    """

    def __init__(self, ttl_s: float = DEFAULT_CARD_TTL_S, max_items: int = 500) -> None:
        self._ttl_s = float(ttl_s)
        self._max_items = max(1, int(max_items))
        self._items: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()

    def save(self, message_id: str, card_json: str) -> None:
        if not message_id or not card_json:
            return
        expires_at = time.time() + self._ttl_s
        with self._lock:
            self._items[message_id] = (expires_at, card_json)
            overflow = len(self._items) - self._max_items
            if overflow > 0:
                for key, _ in sorted(self._items.items(), key=lambda kv: kv[1][0])[:overflow]:
                    self._items.pop(key, None)

    def load(self, message_id: str) -> Optional[str]:
        with self._lock:
            entry = self._items.get(message_id)
            if entry is None:
                return None
            expires_at, card_json = entry
            if expires_at < time.time():
                self._items.pop(message_id, None)
                return None
            return card_json


def _card_only_response(card_json: str) -> P2CardActionTriggerResponse:
    """构造「只更新卡片、不弹 toast」的回调响应；卡片 JSON 解析失败时退化为空响应。"""
    try:
        card = json.loads(card_json)
    except (TypeError, ValueError):
        return P2CardActionTriggerResponse()
    if not isinstance(card, dict):
        return P2CardActionTriggerResponse()
    return P2CardActionTriggerResponse({"card": {"type": "raw", "data": card}})


class MessageDeduper:
    """进程内 TTL 去重表（线程安全）。

    用于挡住飞书因 ACK 超时/失败产生的重复投递；`message_id` 是官方要求的幂等键，
    缺省时退回 `event_id`。跨进程去重仍由 gateway 的 `SET NX` 负责，两者互不冲突。

    回调处理失败时可调用 `forget(key)`，让下一次重推仍能被处理（避免消息丢失）。
    """

    def __init__(self, *, ttl_s: float = DEFAULT_DEDUPE_TTL_S, max_entries: int = 1024) -> None:
        self._ttl_s = max(float(ttl_s), 0.0)
        self._max_entries = max(int(max_entries), 1)
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def seen(self, key: str | None) -> bool:
        """登记并判断：首次返回 False，窗口内重复返回 True；空 key 视为不重复。"""
        if not key:
            return False
        now = time.monotonic()
        with self._lock:
            self._evict(now)
            if key in self._seen:
                return True
            self._seen[key] = now
            while len(self._seen) > self._max_entries:
                self._seen.pop(next(iter(self._seen)))
            return False

    def forget(self, key: str | None) -> None:
        if not key:
            return
        with self._lock:
            self._seen.pop(key, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)

    def _evict(self, now: float) -> None:
        if not self._ttl_s:
            self._seen.clear()
            return
        expired = [key for key, ts in self._seen.items() if now - ts >= self._ttl_s]
        for key in expired:
            del self._seen[key]


def parse_p2_message(
    data: Optional[P2ImMessageReceiveV1],
    *,
    download: Any = None,
) -> Optional[IncomingMessage]:
    """把飞书 `im.message.receive_v1` 事件转成平台无关的 `IncomingMessage`（契约 §6.2）。

    过滤规则：
    - 只收 `sender_type in (None, "user")`（过滤机器人/应用自身消息，避免自问自答）；
    - `text` 直接取正文；`image` / `file` / `audio` / `media` 通过 `download` 回调落盘，
      文本里写本地路径（`Read` 能读图，VisionAdapter 负责多模态）；
    - `download=None` 或下载失败 → 记日志后跳过（不影响纯文本链路）；
    - `content` 解析失败按空文本/无附件处理；
    - 群聊文本里的 `@_user_1` 占位符按 `mentions[].key` 删除；
    - 清洗后为空 → 返回 None（例如只在群里 @ 了机器人、没说话）。
    """
    if data is None:
        return None
    event = getattr(data, "event", None)
    message = getattr(event, "message", None)
    if message is None:
        return None

    sender = getattr(event, "sender", None)
    sender_type = getattr(sender, "sender_type", None)
    if sender_type not in (None, "user"):
        logger.debug("跳过非用户消息 sender_type=%s", sender_type)
        return None

    message_id = getattr(message, "message_id", "") or ""
    message_type = getattr(message, "message_type", None)
    if message_type not in ("text", "image", "file", "audio", "media"):
        logger.info("暂不支持的消息类型 message_type=%s message_id=%s", message_type, message_id)
        return None

    content = getattr(message, "content", "") or ""
    try:
        body = json.loads(content) if content else {}
    except (json.JSONDecodeError, AttributeError, TypeError):
        logger.warning("消息 content 不是合法 JSON，按空文本处理 message_id=%s", message_id)
        body = {}
    if not isinstance(body, dict):
        body = {}

    attachment = ""
    if message_type == "text":
        text = str(body.get("text") or "")
        mentions = getattr(message, "mentions", None) or []
        for mention in mentions:
            key = getattr(mention, "key", None)
            if key:
                text = text.replace(key, "")
        text = text.strip()
        if not text:
            return None
    else:
        resource_key = str(body.get("image_key") or body.get("file_key") or "")
        file_name = str(body.get("file_name") or "")
        if not resource_key or download is None:
            logger.info(
                "附件消息无法落盘 message_type=%s message_id=%s（无 key 或无下载器）",
                message_type, message_id,
            )
            return None
        attachment = str(download(message_id, resource_key, message_type, file_name) or "")
        if not attachment:
            logger.warning("附件下载失败 message_type=%s message_id=%s", message_type, message_id)
            return None
        if message_type == "image":
            text = f"[图片] {attachment}（本地路径，可用 Read 查看）"
        elif message_type == "file":
            text = f"[文件] {file_name or '未命名'} -> {attachment}"
        else:
            text = f"[{message_type}] -> {attachment}"

    sender_id_obj = getattr(sender, "sender_id", None)
    sender_id = getattr(sender_id_obj, "open_id", "") or ""

    header = getattr(data, "header", None)
    # 优先用消息自身的 create_time（会话时间），缺失时退回事件头的 create_time
    create_time = _to_int(getattr(message, "create_time", None)) or _to_int(
        getattr(header, "create_time", None)
    )

    return IncomingMessage(
        channel="feishu",
        chat_id=getattr(message, "chat_id", "") or "",
        chat_type=getattr(message, "chat_type", "") or "p2p",
        message_id=message_id,
        event_id=getattr(header, "event_id", "") or "",
        sender_id=sender_id,
        text=text,
        create_time=create_time,
        thread_id=getattr(message, "thread_id", None) or None,
        attachments=[attachment] if attachment else [],
        raw={
            "message_type": message_type,
            "content": content,
            "attachment": attachment,
            # 引用回复：parent_id = 被引用消息，root_id = 引用链首条。gateway 入队时
            # 据此把追问定向到所属任务；这里只透传，不做解析。
            "parent_id": getattr(message, "parent_id", "") or "",
            "root_id": getattr(message, "root_id", "") or "",
        },
    )


class FeishuChannel(Channel):
    """飞书实现：OpenAPI 发送 + WebSocket 长连接接收。"""

    name = "feishu"

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        domain: str = "https://open.feishu.cn",
        *,
        log_level: int = lark.LogLevel.INFO,
        max_text_chars: int = DEFAULT_MAX_TEXT_CHARS,
        dedupe_ttl_s: float = DEFAULT_DEDUPE_TTL_S,
        inbox_dir: Optional[str] = None,
        image_max_bytes: int = DEFAULT_IMAGE_MAX_BYTES,
        file_max_bytes: int = DEFAULT_FILE_MAX_BYTES,
        card_store: Optional[Any] = None,
        on_card_action: Optional[Callable[..., None]] = None,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._domain = domain
        self._log_level = log_level
        self.max_text_chars = int(max_text_chars)
        self._dedupe_ttl_s = float(dedupe_ttl_s)
        self._image_max_bytes = int(image_max_bytes)
        self._file_max_bytes = int(file_max_bytes)
        self._inbox_dir = Path(inbox_dir) if inbox_dir else Path.home() / ".assistant" / "state" / "inbox"
        # 卡片存档：回调里拿不到原卡内容，只能靠发送时按 message_id 存下来再重建。
        self._card_store = card_store if card_store is not None else InMemoryCardStore()
        self._on_card_action = on_card_action
        self._card_action_deduper = MessageDeduper(ttl_s=max(self._dedupe_ttl_s, 300.0))
        # chat_id → chat_type（来自入站消息），发卡时一起存档，回调入队时还原会话类型。
        self._chat_types: dict[str, str] = {}
        # OpenAPI 客户端（发消息用）；长连接客户端是另一个对象，在 run_forever 里创建。
        self._api = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .domain(domain)
            .log_level(log_level)
            .build()
        )

    # ------------------------------------------------------------------ 收附件
    def _fetch_attachment(self, message_id: str, resource_key: str, kind: str, file_name: str = "") -> str:
        """下载图片/文件到 `inbox_dir`，返回本地绝对路径；失败返回空串（不抛）。"""
        try:
            from lark_oapi.api.im.v1 import GetMessageResourceRequest

            request = (
                GetMessageResourceRequest.builder()
                .message_id(message_id)
                .file_key(resource_key)
                .type(kind)
                .build()
            )
            response = self._api.im.v1.message_resource.get(request)
            if not response.success() or response.file is None:
                logger.warning(
                    "附件下载失败 message_id=%s kind=%s code=%s msg=%s",
                    message_id, kind, getattr(response, "code", ""), getattr(response, "msg", ""),
                )
                return ""
            payload = response.file.read()
            if isinstance(payload, str):
                payload = payload.encode()
            if not payload:
                return ""
            suffix = Path(file_name).suffix if file_name else ""
            if not suffix:
                suffix = ".png" if kind == "image" else ".bin"
            self._inbox_dir.mkdir(parents=True, exist_ok=True)
            target = self._inbox_dir / f"{uuid.uuid4().hex}{suffix}"
            target.write_bytes(payload)
            return str(target)
        except Exception:  # noqa: BLE001 - 下载失败不能影响长连接 ACK
            logger.warning("附件下载异常 message_id=%s kind=%s", message_id, kind, exc_info=True)
            return ""

    # ------------------------------------------------------------------ 发送
    def send_text(
        self,
        *,
        chat_id: str,
        text: str,
        reply_to_message_id: Optional[str] = None,
        thread_id: Optional[str] = None,
    ) -> SendResult:
        """发一条消息，失败不抛异常（统一用 `SendResult` 表达）。

        正文含结构化 markdown（列表 / 表格 / 代码块 / 链接 / 行内代码）时发 interactive
        卡片，让手机端真正渲染出来；其余情况以及卡片不可用时仍发纯文本。

        纯空白文本（`text.strip()` 为空）直接拒绝，避免发一条没有任何内容的空消息。

        - 超过 `max_text_chars`（卡片路径是 `CARD_CHUNK_CHARS`）时自动分段：
          - 有 `chat_id`：第 1 段用 reply（若给了 `reply_to_message_id`），其余段用 create；
          - 没有 `chat_id` 只有 `reply_to_message_id`：所有段都 reply 到同一条消息；
        - 任一段失败就停止后续发送，返回 `ok=False` 并带上失败段的 `code/error`；
        - 卡片方案不可用（不支持的 HTML / 代码块被切开 / 请求体超 30KB / 卡片发送失败）
          时降级为该段纯文本，并打 `warning` 日志说明原因；
        - 返回的 `message_id` 是**第 1 段**的 ID（卡片与文本都一样），供上层幂等记录使用；
        - `thread_id` 仅保留接口形状：飞书消息接口没有对应参数，忽略。
        """
        body = text or ""
        if not body.strip():
            logger.warning("拒绝发送空文本 chat_id=%s", chat_id)
            return SendResult(ok=False, error="empty_text")
        if not chat_id and not reply_to_message_id:
            logger.warning("缺少 chat_id / reply_to_message_id，无法发送")
            return SendResult(ok=False, error="missing_chat_id")

        card_chunks, reason = plan_markdown_card(body)
        if card_chunks:
            sizes = [len(build_markdown_card(chunk).encode("utf-8")) for chunk in card_chunks]
            logger.info(
                "发送方式 mode=card chat_id=%s parts=%d bytes=%s",
                chat_id, len(card_chunks), sizes,
            )
            return self._send_card_chunks(
                chat_id=chat_id,
                chunks=card_chunks,
                reply_to_message_id=reply_to_message_id,
            )
        # `not_structured` 是正常情况（本来就该发纯文本）；其余是卡片降级，用 warning 区分。
        if reason == "not_structured":
            logger.info("发送方式 mode=text chat_id=%s reason=%s", chat_id, reason)
        else:
            logger.warning("卡片降级为纯文本 chat_id=%s reason=%s", chat_id, reason)
        return self._send_text_chunks(
            chat_id=chat_id,
            text=body,
            reply_to_message_id=reply_to_message_id,
        )

    def _send_text_chunks(
        self,
        *,
        chat_id: str,
        text: str,
        reply_to_message_id: Optional[str],
    ) -> SendResult:
        """纯文本发送（含自动分段）；也是卡片发送失败/不可用时的降级路径。"""
        chunks = split_text(text, limit=self.max_text_chars)
        if not chunks:
            return SendResult(ok=False, error="empty_text")

        first_message_id = ""
        for index, chunk in enumerate(chunks):
            use_reply = bool(reply_to_message_id) and (index == 0 or not chat_id)
            result = self._send_chunk(
                chat_id=chat_id,
                text=chunk,
                reply_to_message_id=reply_to_message_id,
                use_reply=use_reply,
                part=index + 1,
                parts=len(chunks),
            )
            if not result.ok:
                return SendResult(
                    ok=False,
                    message_id=first_message_id,
                    error=result.error,
                    code=result.code,
                )
            if index == 0:
                first_message_id = result.message_id
        return SendResult(ok=True, message_id=first_message_id)

    def _send_card_chunks(
        self,
        *,
        chat_id: str,
        chunks: list[str],
        reply_to_message_id: Optional[str],
    ) -> SendResult:
        """按卡片逐段发送；单段卡片失败时只把该段降级为纯文本，不影响已发出的段。"""
        first_message_id = ""
        for index, chunk in enumerate(chunks):
            use_reply = bool(reply_to_message_id) and (index == 0 or not chat_id)
            content = build_markdown_card(chunk)
            result = self._send_resource_message(
                chat_id=chat_id,
                msg_type="interactive",
                content=content,
                reply_to_message_id=reply_to_message_id if use_reply else None,
            )
            if not result.ok:
                logger.warning(
                    "卡片发送失败，该段降级为纯文本 chat_id=%s part=%s/%s code=%s error=%s bytes=%d",
                    chat_id, index + 1, len(chunks), result.code, result.error,
                    len(content.encode("utf-8")),
                )
                result = self._send_text_chunks(
                    chat_id=chat_id,
                    text=chunk,
                    reply_to_message_id=reply_to_message_id if use_reply else None,
                )
                if not result.ok:
                    return SendResult(
                        ok=False,
                        message_id=first_message_id,
                        error=result.error,
                        code=result.code,
                    )
            if index == 0:
                first_message_id = result.message_id
        return SendResult(ok=True, message_id=first_message_id)

    def send_action_card(
        self,
        *,
        chat_id: str,
        text: str,
        options: list[dict[str, str]],
        header_title: str = "",
        reply_to_message_id: Optional[str] = None,
    ) -> SendResult:
        """发一张「正文 + 按钮」的卡片，并按 message_id 存档供回调重建。

        `options` 每项 `{"label","action"}`；点击后喉回传 `{"action","label"}`。
        存档失败不回滚发送（用户仍能看到卡片），只是该卡片的点击无法原地更新。
        """
        try:
            content = build_action_card(text, options, header_title=header_title)
        except ValueError as exc:
            logger.warning("构造操作卡片失败 chat_id=%s reason=%s", chat_id, exc)
            return SendResult(ok=False, error=f"invalid_options: {exc}")

        result = self._send_resource_message(
            chat_id=chat_id,
            msg_type="interactive",
            content=content,
            reply_to_message_id=reply_to_message_id,
        )
        if result.ok and result.message_id:
            try:
                self._card_store.save(result.message_id, content)
            except Exception:  # noqa: BLE001 - 存档失败不影响已发出的卡片
                logger.exception("卡片存档失败 message_id=%s", result.message_id)
            logger.info(
                "操作卡片已发送 message_id=%s chat_id=%s buttons=%d bytes=%d",
                result.message_id, chat_id, len(options), len(content.encode("utf-8")),
            )
        return result

    def handle_card_action(self, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        """卡片按钮回调：只做校验 → 重建卡片 → 入队，必须在毫秒级返回。

        长连接是同一个事件循环同步处理，这里等 router 会拖慢 `im.message.receive_v1`
        的 ACK；因此真正的业务动作一律丢给 `on_card_action` 回调（gateway 只做 XADD）。

        响应体只带 `card`、不带 `toast`：飞书会用这张卡重渲染同一条消息。
        """
        try:
            header = getattr(data, "header", None)
            event = getattr(data, "event", None)
            operator = getattr(event, "operator", None)
            action = getattr(event, "action", None)
            context = getattr(event, "context", None)

            value = getattr(action, "value", None)
            message_id = getattr(context, "open_message_id", "") or ""
            chat_id = getattr(context, "open_chat_id", "") or ""
            operator_id = getattr(operator, "open_id", "") or ""
            event_id = getattr(header, "event_id", "") or ""

            logger.info(
                "收到卡片回调 event_id=%s message_id=%s chat_id=%s operator=%s tag=%s value=%s",
                event_id, message_id, chat_id, operator_id,
                getattr(action, "tag", None), value,
            )

            if not message_id or not chat_id or not isinstance(value, dict) or not value:
                logger.warning(
                    "卡片回调参数不完整，返回空响应 event_id=%s message_id=%s chat_id=%s",
                    event_id, message_id, chat_id,
                )
                return P2CardActionTriggerResponse()
            if not operator_id:
                logger.warning("卡片回调缺少 operator.open_id，返回空响应 event_id=%s", event_id)
                return P2CardActionTriggerResponse()

            dedupe_key = f"{message_id}:{action_digest(value)}"
            if self._card_action_deduper.seen(dedupe_key):
                logger.info("卡片回调重复点击，跳过入队 message_id=%s value=%s", message_id, value)
                card_json = self._card_store.load(message_id)
                return _card_only_response(card_json) if card_json else P2CardActionTriggerResponse()

            card_json = self._card_store.load(message_id)
            if not card_json:
                # 常见于网关重启后点旧卡片：无法重建卡片，但点击意图不能丢。
                logger.warning(
                    "卡片存档缺失，仅入队不更新卡片 message_id=%s", message_id
                )
                self._dispatch_card_action(chat_id, message_id, operator_id, value)
                return P2CardActionTriggerResponse()

            decided = mark_card_decided(card_json, value)
            if decided is None:
                logger.warning(
                    "卡片里找不到匹配的回传值，丢弃本次点击 message_id=%s value=%s",
                    message_id, value,
                )
                return P2CardActionTriggerResponse()

            self._dispatch_card_action(chat_id, message_id, operator_id, value)
            return _card_only_response(decided)
        except Exception:  # noqa: BLE001 - 回调里绝不抛，避免 SDK 回 500 让用户看到报错
            logger.exception("处理卡片回调失败，返回空响应")
            return P2CardActionTriggerResponse()

    def _dispatch_card_action(
        self,
        chat_id: str,
        message_id: str,
        operator_id: str,
        value: dict[str, Any],
    ) -> None:
        """把「用户点了哪个选项」交给 gateway 入队；这里不阻塞、不等待。"""
        if self._on_card_action is None:
            logger.warning("未注册卡片回调处理器，丢弃点击 message_id=%s", message_id)
            return
        label = str(value.get("label") or value.get("action") or "未知选项")
        extras = {key: val for key, val in value.items() if key != "label"}
        text = f'（卡片操作）你点了"{label}"'
        if extras:
            text += "；value=" + json.dumps(extras, ensure_ascii=False, separators=(",", ":"))
        try:
            self._on_card_action(
                text=text,
                chat_id=chat_id,
                chat_type=self._chat_types.get(chat_id, "p2p"),
                dedupe_key=f"card:{message_id}:{action_digest(value)}",
                operator_id=operator_id,
            )
        except Exception:  # noqa: BLE001
            logger.exception("卡片点击入队失败 message_id=%s", message_id)

    def _send_chunk(
        self,
        *,
        chat_id: str,
        text: str,
        reply_to_message_id: Optional[str],
        use_reply: bool,
        part: int,
        parts: int,
    ) -> SendResult:
        started = time.monotonic()
        try:
            content = json.dumps({"text": text}, ensure_ascii=False)
            if use_reply:
                body = (
                    ReplyMessageRequestBody.builder()
                    .content(content)
                    .msg_type("text")
                    .build()
                )
                request = (
                    ReplyMessageRequest.builder()
                    .message_id(reply_to_message_id or "")
                    .request_body(body)
                    .build()
                )
                response = self._api.im.v1.message.reply(request)
            else:
                body = (
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type("text")
                    .content(content)
                    .build()
                )
                request = (
                    CreateMessageRequest.builder()
                    .receive_id_type("chat_id")
                    .request_body(body)
                    .build()
                )
                response = self._api.im.v1.message.create(request)
        except Exception as exc:  # 网络异常等：不让调用方（router 工具）崩掉
            logger.exception("发送消息异常 chat_id=%s part=%s/%s", chat_id, part, parts)
            return SendResult(ok=False, error=f"{type(exc).__name__}: {exc}")

        duration_ms = int((time.monotonic() - started) * 1000)
        if not response.success():
            raw_code = getattr(response, "code", None)
            code = _to_int(raw_code, default=0) if raw_code is not None else None
            msg = getattr(response, "msg", "") or ""
            logger.warning(
                "发送失败 chat_id=%s part=%s/%s code=%s msg=%s duration_ms=%s",
                chat_id, part, parts, code, msg, duration_ms,
            )
            return SendResult(ok=False, error=f"code={code} msg={msg}", code=code)

        data = getattr(response, "data", None)
        message_id = getattr(data, "message_id", "") or ""
        logger.info(
            "发送成功 chat_id=%s part=%s/%s message_id=%s reply_to=%s duration_ms=%s",
            chat_id, part, parts, message_id, reply_to_message_id or "-", duration_ms,
        )
        return SendResult(ok=True, message_id=message_id)

    # ------------------------------------------------------------------ 发送文件
    def _send_resource_message(
        self,
        *,
        chat_id: str,
        msg_type: str,
        content: str,
        reply_to_message_id: Optional[str],
    ) -> SendResult:
        """用已构造好的 `content` 发一条指定 `msg_type` 的消息（图片 / 文件 / 卡片）。"""
        started = time.monotonic()
        try:
            if reply_to_message_id:
                body = (
                    ReplyMessageRequestBody.builder()
                    .content(content)
                    .msg_type(msg_type)
                    .build()
                )
                request = (
                    ReplyMessageRequest.builder()
                    .message_id(reply_to_message_id)
                    .request_body(body)
                    .build()
                )
                response = self._api.im.v1.message.reply(request)
            else:
                body = (
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type(msg_type)
                    .content(content)
                    .build()
                )
                request = (
                    CreateMessageRequest.builder()
                    .receive_id_type("chat_id")
                    .request_body(body)
                    .build()
                )
                response = self._api.im.v1.message.create(request)
        except Exception as exc:  # noqa: BLE001
            logger.exception("发送 %s 消息异常 chat_id=%s", msg_type, chat_id)
            return SendResult(ok=False, error=f"{type(exc).__name__}: {exc}")

        duration_ms = int((time.monotonic() - started) * 1000)
        if not response.success():
            raw_code = getattr(response, "code", None)
            code = _to_int(raw_code, default=0) if raw_code is not None else None
            msg = getattr(response, "msg", "") or ""
            logger.warning(
                "发送 %s 消息失败 chat_id=%s code=%s msg=%s duration_ms=%s",
                msg_type, chat_id, code, msg, duration_ms,
            )
            return SendResult(ok=False, error=f"code={code} msg={msg}", code=code)
        data = getattr(response, "data", None)
        logger.info(
            "发送 %s 消息成功 chat_id=%s message_id=%s duration_ms=%s",
            msg_type, chat_id, getattr(data, "message_id", ""), duration_ms,
        )
        return SendResult(ok=True, message_id=getattr(data, "message_id", "") or "")

    def _precheck(self, path: str, *, max_bytes: int, kind: str) -> tuple[Path | None, str]:
        """本地预检：绝对路径 + 存在 + 大小 + 图片后缀。返回 `(path, 错误码)`。"""
        target = Path(path)
        if not target.is_absolute():
            return None, "path_not_absolute"
        try:
            size = target.stat().st_size
        except OSError:
            return None, "not_found"
        if not target.is_file():
            return None, "not_a_file"
        if size > max_bytes:
            return None, f"oversized_{kind}"
        if kind == "image" and target.suffix.lower() not in IMAGE_SUFFIXES:
            return None, "unsupported_image_type"
        return target, ""

    def send_image(
        self,
        *,
        chat_id: str,
        path: str,
        reply_to_message_id: Optional[str] = None,
    ) -> SendResult:
        """上传本地图片（`im/v1/images`）→ 发 `image` 消息；失败不抛异常。"""
        target, reason = self._precheck(path, max_bytes=self._image_max_bytes, kind="image")
        if target is None:
            logger.warning("图片预检失败 path=%s reason=%s", path, reason)
            return SendResult(ok=False, error=reason)
        try:
            with open(target, "rb") as fh:
                request = (
                    CreateImageRequest.builder()
                    .request_body(
                        CreateImageRequestBody.builder()
                        .image(fh)
                        .image_type("message")
                        .build()
                    )
                    .build()
                )
                response = self._api.im.v1.image.create(request)
        except Exception as exc:  # noqa: BLE001
            logger.exception("上传图片异常 path=%s", path)
            return SendResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        if not response.success():
            raw_code = getattr(response, "code", None)
            code = _to_int(raw_code, default=0) if raw_code is not None else None
            msg = getattr(response, "msg", "") or ""
            logger.warning("上传图片失败 path=%s code=%s msg=%s", path, code, msg)
            return SendResult(ok=False, error=f"upload_failed code={code} msg={msg}", code=code)
        image_key = getattr(getattr(response, "data", None), "image_key", "") or ""
        if not image_key:
            return SendResult(ok=False, error="empty_image_key")
        return self._send_resource_message(
            chat_id=chat_id,
            msg_type="image",
            content=json.dumps({"image_key": image_key}, ensure_ascii=False),
            reply_to_message_id=reply_to_message_id,
        )

    def send_file(
        self,
        *,
        chat_id: str,
        path: str,
        name: str = "",
        reply_to_message_id: Optional[str] = None,
    ) -> SendResult:
        """上传本地文件（`im/v1/files`）→ 发 `file` 消息；失败不抛异常。"""
        target, reason = self._precheck(path, max_bytes=self._file_max_bytes, kind="file")
        if target is None:
            logger.warning("文件预检失败 path=%s reason=%s", path, reason)
            return SendResult(ok=False, error=reason)
        display_name = (name or target.name).strip() or target.name
        try:
            with open(target, "rb") as fh:
                request = (
                    CreateFileRequest.builder()
                    .request_body(
                        CreateFileRequestBody.builder()
                        .file(fh)
                        .file_type("stream")
                        .file_name(display_name)
                        .build()
                    )
                    .build()
                )
                response = self._api.im.v1.file.create(request)
        except Exception as exc:  # noqa: BLE001
            logger.exception("上传文件异常 path=%s", path)
            return SendResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        if not response.success():
            raw_code = getattr(response, "code", None)
            code = _to_int(raw_code, default=0) if raw_code is not None else None
            msg = getattr(response, "msg", "") or ""
            logger.warning("上传文件失败 path=%s code=%s msg=%s", path, code, msg)
            return SendResult(ok=False, error=f"upload_failed code={code} msg={msg}", code=code)
        file_key = getattr(getattr(response, "data", None), "file_key", "") or ""
        if not file_key:
            return SendResult(ok=False, error="empty_file_key")
        return self._send_resource_message(
            chat_id=chat_id,
            msg_type="file",
            content=json.dumps({"file_key": file_key}, ensure_ascii=False),
            reply_to_message_id=reply_to_message_id,
        )

    # ------------------------------------------------------------------ 接收
    def build_dispatcher(self, on_message: MessageHandler) -> "lark.EventDispatcherHandler":
        """构造事件分发器；`on_message` 必须是毫秒级返回的轻函数。

        包装层只做三件事：记原始事件日志 → 解析 → 进程内去重，然后调用 `on_message`。
        任何异常都在这里吞掉并记日志，避免 SDK 回 500 触发飞书无限重推。
        """
        deduper = MessageDeduper(ttl_s=self._dedupe_ttl_s)

        def _on_p2_im_message_receive_v1(data: P2ImMessageReceiveV1) -> None:
            try:
                header = getattr(data, "header", None)
                event = getattr(data, "event", None)
                message = getattr(event, "message", None)
                sender = getattr(event, "sender", None)
                logger.info(
                    "收到原始事件 event_type=%s event_id=%s sender_type=%s "
                    "message_type=%s message_id=%s chat_id=%s chat_type=%s",
                    getattr(header, "event_type", None),
                    getattr(header, "event_id", None),
                    getattr(sender, "sender_type", None),
                    getattr(message, "message_type", None),
                    getattr(message, "message_id", None),
                    getattr(message, "chat_id", None),
                    getattr(message, "chat_type", None),
                )

                incoming = parse_p2_message(data, download=self._fetch_attachment)
                if incoming is None:
                    return

                # 记下 chat_id → chat_type，发操作卡片时一起存档，回调入队时还原。
                self._chat_types[incoming.chat_id] = incoming.chat_type

                dedupe_key = incoming.message_id or incoming.event_id
                if deduper.seen(dedupe_key):
                    logger.info(
                        "重复投递，已忽略 message_id=%s event_id=%s",
                        incoming.message_id, incoming.event_id,
                    )
                    return

                try:
                    on_message(incoming)
                except Exception:
                    # 交给 gateway 后会 Redis SETNX + XADD；失败时释放本地去重键，
                    # 让飞书的下一次重推仍有机会被处理。
                    deduper.forget(dedupe_key)
                    logger.exception(
                        "on_message 回调失败（已释放本地去重） message_id=%s",
                        incoming.message_id,
                    )
            except Exception:
                logger.exception("处理飞书事件失败，已忽略（避免触发飞书重推）")

        return (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(_on_p2_im_message_receive_v1)
            .register_p2_card_action_trigger(self.handle_card_action)
            .build()
        )

    def run_forever(self, on_message: MessageHandler) -> None:
        """启动长连接并阻塞当前线程；断线重连由 SDK 内部处理。"""
        dispatcher = self.build_dispatcher(on_message)
        ws_client = lark.ws.Client(
            self._app_id,
            self._app_secret,
            event_handler=dispatcher,
            log_level=self._log_level,
            domain=self._domain,
            auto_reconnect=True,
        )

        def _on_reconnecting() -> None:
            logger.warning("飞书长连接断开，SDK 正在重连…")

        def _on_reconnected() -> None:
            logger.info("飞书长连接已恢复")

        ws_client.on_reconnecting = _on_reconnecting
        ws_client.on_reconnected = _on_reconnected

        logger.info("正在建立飞书长连接（不需要公网 IP）…")
        try:
            ws_client.start()  # 阻塞；断线重连在 SDK 内部完成
        except Exception:
            logger.exception("飞书长连接异常退出")
            raise
        logger.warning("飞书长连接已退出")
