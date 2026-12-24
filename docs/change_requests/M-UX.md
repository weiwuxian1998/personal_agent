# M-UX 契约变更请求（单窗口多任务归属链路）

分支：`ux/task-attribution`　　依据：`docs/单窗口多任务体验优化建议-2026-12-23.html` 第一步（01 话题串归属 / 02 引用定向 / 04 通知白名单）

本分支为单人主线式开发，已直接按下述内容修改冻结文件 `bus/envelope.py`；此文档按 §11 备案，供主线复核后同步进 `ENGINEERING_CONTRACT.md`。`contracts.py` 未改（引用字段走 `IncomingMessage.raw` 与事件 payload 自由字段）。

## 1. `bus/envelope.py` 新增键与常量

| 名称 | 值 / 签名 | 用途 |
|---|---|---|
| `TASK_ANCHOR_PREFIX` | `"asst:task:anchor:"` | 任务话题串锚点：该任务第一条已发成功的消息 id（gateway `SET NX` 写入） |
| `MSG_TASK_PREFIX` | `"asst:msg:task:"` | 已发消息 → 所属任务映射（用户引用追问时 gateway 据此定向） |
| `TASK_ANCHOR_TTL_S` | `14 * 86400` | 两类键的 TTL，与卡片可更新有效期一致 |
| `task_anchor_key(task_id)` | `str -> str` | 锚点键名 |
| `msg_task_key(message_id)` | `str -> str` | 映射键名 |

影响模块：`main_gateway.py`（OutboxSender 写、enqueue 读）。router/worker 不直接碰这两类键。

## 2. `render_digest` 行为变化

- worker 行：`任务 <尾8位>` → `任务《title》[完整 task_id]`（title 缺失时退回 `任务 [完整 task_id]`）。完整 id 是为了 router 能直接把它传给 `ReplyUser(task_id=...)` / `send_message_to_session`，不再多查一次 `list_sessions`。
- 用户行：payload 带 `ref_task_id` 时追加「（引用了任务《…》[id]的消息，是对该任务的追问）」。
- `system/kind=task_watch` 行：payload 带 `title` 时同样渲染任务名与完整 id。

## 3. 事件 payload 新增字段（自由字段，非信封结构变更）

| 事件 | 新字段 | 写入方 | 读取方 |
|---|---|---|---|
| `worker_message` / `worker_notice` | `title` | `tools/worker_messages.py`、`worker_runner._notify_background` | `render_digest` |
| `system/kind=task_watch` | `title` | `main_gateway.TaskWatchdog` | `render_digest` |
| `router_message(kind=reply)` | `task_id`（可空） | `tools/reply.py`（ReplyUser 新参数） | `OutboxSender`（锚点引用 + 映射登记） |
| `user_message` | `parent_id` / `root_id` / `ref_task_id` / `ref_task_title`（均可空） | `channel/feishu.parse_p2_message`（raw 透传）→ `Gateway.enqueue`（解析） | `render_digest` |

`worker_result` 原本就带 `title`（`worker_runner._publish`），本次只是 digest 开始使用它。

## 4. 其他行为变化（非冻结文件，备案）

- `main_router._process_batch`：无 user_message 的批次复用事件自带 trace_id（= 派发轮 trace），不再每轮新起 ULID；turns.jsonl / 前端的结果轮与最初请求保持同一归属线。
- `main_router` turns 的 `replies[]` 增加 `task_id` 字段（附加式，旧记录无此键）。
- `agents/prompt.py` router_prompt：新增「通知分级」节（结果/失败/提问必须出声，中间进度默认沉默）；ReplyUser 传 task_id 纪律；引用标注 → `send_message_to_session` 定向路由。