"""Redis 键名、Stream 协议与事件信封的读写工具。

**本文件由主线维护**（所有模块都 import 它，改动必须走契约变更流程）。
数据结构的定义在 `types.py`；这里只放常量与纯函数，不 import redis。
"""

from __future__ import annotations

from typing import Any, Iterable

from contracts import Event, now_iso

# ----------------------------------------------------------------------------- Stream / key
ROUTER_STREAM = "asst:stream:router"
ROUTER_GROUP = "router"
ROUTER_CONSUMER = "router-1"
ROUTER_STREAM_MAXLEN = 10000

# router → gateway 的发送队列（契约 §9.1）：router 只写这里，真正调用渠道 API 的
# 是 gateway。这样 router 进程无需 `build_channel()`，也就不会在冷启动时
# `import lark_oapi`（实测约 47–51s）。
OUTBOX_STREAM = "asst:stream:outbox"
OUTBOX_GROUP = "gateway-sender"
OUTBOX_CONSUMER = "gateway-1"
OUTBOX_STREAM_MAXLEN = 1000

WORKER_STREAM_MAXLEN = 200

# 只给界面看的旁路流：派发等「前端要立刻看到」的事实写这里，**不进 ROUTER_STREAM**
# （router 消费整条流，多一条就是一次唤醒 + 一轮模型调用）。由 protocol_adapter
# tail 后经 WS 以 `stream: "ui"` 广播。
UI_STREAM = "asst:stream:ui"
UI_STREAM_MAXLEN = 500

ROUTER_HEARTBEAT_KEY = "asst:router:heartbeat"
ROUTER_SPAWNING_KEY = "asst:router:spawning"
ROUTER_STATE_KEY = "asst:router:state"

DEDUPE_FEISHU_PREFIX = "asst:dedupe:feishu:"
REPLY_IDEM_PREFIX = "asst:reply:idem:"
# 任务话题串：anchor = 该任务第一条已发成功的消息（后续无触发消息的回报自动引用它）；
# msg_task = 已发消息 → 所属任务（用户引用其中任何一条追问时据此定向路由）。
TASK_ANCHOR_PREFIX = "asst:task:anchor:"
MSG_TASK_PREFIX = "asst:msg:task:"
TASK_ANCHOR_TTL_S = 14 * 86400
SESSION_LOCK_PREFIX = "asst:session:lock:"
QUESTION_ANSWERED_PREFIX = "asst:q:"
TASK_STOP_PREFIX = "asst:task:stop:"
TASK_INFLIGHT_PREFIX = "asst:task:"
TASK_RETRY_PREFIX = "asst:retry:"


def worker_stream(task_id: str) -> str:
    """router → 某 worker 的指令通道（每任务独立，文档 §5.6.1）。"""
    return f"asst:stream:worker:{task_id}"


def worker_group(task_id: str) -> str:
    return f"worker-{task_id}"


def worker_consumer(task_id: str) -> str:
    return f"w-{task_id}-1"


def stop_key(task_id: str) -> str:
    """值 = 当前终止级别 1|2|3（文档 §5.5）。"""
    return f"{TASK_STOP_PREFIX}{task_id}"


def inflight_key(task_id: str) -> str:
    return f"{TASK_INFLIGHT_PREFIX}{task_id}:inflight"


def retry_key(task_id: str) -> str:
    return f"{TASK_RETRY_PREFIX}{task_id}"


def session_lock_key(session_id: str) -> str:
    return f"{SESSION_LOCK_PREFIX}{session_id}"


def question_answered_key(question_id: str) -> str:
    return f"{QUESTION_ANSWERED_PREFIX}{question_id}:answered"


def task_anchor_key(task_id: str) -> str:
    return f"{TASK_ANCHOR_PREFIX}{task_id}"


def msg_task_key(message_id: str) -> str:
    return f"{MSG_TASK_PREFIX}{message_id}"


# ----------------------------------------------------------------------------- 信封读写
REDIS_ENTRY_FIELD = "data"


def new_event(
    type: str,
    source: str,
    payload: dict[str, Any],
    *,
    trace_id: str | None = None,
    dedupe_key: str | None = None,
    event_id: str | None = None,
) -> Event:
    """构造一个合法信封（自动补 id / ts / trace_id）。"""
    return Event(
        type=type,
        source=source,
        payload=payload,
        trace_id=trace_id or "",
        dedupe_key=dedupe_key,
        id=event_id or "",
    )


def event_to_redis(e: Event) -> dict[str, str]:
    """XADD 的 fields：单字段 `data` 存整段 JSON，避免字段名漂移。"""
    return {REDIS_ENTRY_FIELD: e.to_json()}


def event_from_redis(fields: dict[str, str]) -> Event:
    """XREADGROUP / XAUTOCLAIM 返回的 fields → Event。"""
    raw = fields.get(REDIS_ENTRY_FIELD)
    if not raw:
        raise ValueError("stream entry 缺少 data 字段")
    return Event.from_json(raw)


# ----------------------------------------------------------------------------- batch 摘要
_MAX_TEXT_IN_DIGEST = 1200
# 用户原话与 worker 结论给更高上限：这两类文本 router 要**原样转述**（create_session 的
# prompt、给用户的总结），截狠了 worker 拿到的 prompt 会缺尾。上下文膨胀由
# ContextBudgetMiddleware 的 soft/hard 预算兜底，不在摘要层省。
_MAX_USER_TEXT_IN_DIGEST = 16000
_MAX_WORKER_TEXT_IN_DIGEST = 8000


def _clip(text: str, limit: int = _MAX_TEXT_IN_DIGEST) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + f"…（已截断，共 {len(text)} 字）"


def _hhmmss(ts: str) -> str:
    try:
        return ts[11:19]
    except Exception:
        return ts


def render_digest(batch: Iterable[Event], *, now: str | None = None) -> str:
    """把一批事件渲染成本轮唯一的一条 HumanMessage（文档 §4.5）。

    顺序约定：user_message 优先，其余按到达顺序；worker_result 合并为结果清单。
    """
    events = list(batch)
    users = [e for e in events if e.type == "user_message"]
    workers = [e for e in events if e.type in ("worker_result", "worker_message", "worker_notice")]
    timers = [e for e in events if e.type == "timer"]
    systems = [e for e in events if e.type == "system"]

    lines = [f"[唤醒事件 {now or now_iso()}]"]
    for e in users:
        p = e.payload
        # 引用定向：gateway 已把被引用消息解析成任务归属，router 据此把追问发给原 worker。
        ref = ""
        if p.get("ref_task_id"):
            ref_title = str(p.get("ref_task_title") or "")
            ref = (
                f"（引用了任务《{ref_title}》[{p['ref_task_id']}]的消息，是对该任务的追问）"
                if ref_title
                else f"（引用了任务 [{p['ref_task_id']}] 的消息，是对该任务的追问）"
            )
        lines.append(
            f"- 用户({_hhmmss(e.ts)}){ref}：{_clip(p.get('text', ''), _MAX_USER_TEXT_IN_DIGEST)}"
        )
        for attachment in p.get("attachments") or []:
            lines.append(f"  - 附件：{attachment}")
    for e in workers:
        task_id = str(e.payload.get("task_id", ""))
        title = str(e.payload.get("title") or "")
        # 标题 + 完整 task_id：router 汇报时要把 task_id 传给 ReplyUser / send_message_to_session，
        # 只给尾 8 位会逼它再查一次 list_sessions。
        label = f"任务《{title}》[{task_id}]" if title else f"任务 [{task_id}]"
        if e.type == "worker_result":
            result_path = str(e.payload.get("result_path") or "")
            lines.append(
                f"- worker({_hhmmss(e.ts)}) {label} 完成，结果："
                f"{_clip(e.payload.get('text', '') or '（空）', _MAX_WORKER_TEXT_IN_DIGEST)}"
                + (f"（全文落盘于 {result_path}，需要更多细节可用 Read 读取）" if result_path else "")
            )
        elif e.type == "worker_message":
            lines.append(
                f"- worker({_hhmmss(e.ts)}) {label} 提问：{_clip(e.payload.get('text', ''))}"
                f"（deadline {e.payload.get('deadline_s', 30)}s）"
            )
        else:
            lines.append(
                f"- worker({_hhmmss(e.ts)}) {label} 通知({e.payload.get('kind', 'progress')})："
                f"{_clip(e.payload.get('detail', ''))}"
            )
    for e in timers:
        p = e.payload
        lines.append(
            f"- 定时({_hhmmss(e.ts)}) schedule={p.get('schedule_id', '')} 到期：{_clip(p.get('prompt', ''))}"
        )
    for e in systems:
        p = e.payload
        if p.get("kind") == "task_watch":
            watch_title = str(p.get("title") or "")
            watch_label = (
                f"任务《{watch_title}》[{p.get('task_id', '')}]"
                if watch_title
                else f"任务 {str(p.get('task_id', ''))[-8:]}"
            )
            lines.append(
                f"- 系统({_hhmmss(e.ts)}) {watch_label} 异常："
                f"{p.get('reason', '')}（不要自动重派，提醒用户三选一）"
            )
        else:
            lines.append(f"- 系统({_hhmmss(e.ts)})：{_clip(str(p))}")

    lines.append("请判断是否需要回复用户；只有调用 ReplyUser 才会真正发消息。")
    return "\n".join(lines)
