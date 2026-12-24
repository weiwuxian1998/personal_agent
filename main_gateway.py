"""Gateway 进程入口：常驻收消息 + 按需拉起 router（契约 §9.1）。

职责：
1. 渠道（飞书长连接 / 控制台）收到消息 → 进程内毫秒级返回 → 入 Redis Stream；
2. 去重：同一条 `message_id` 只入队一次（跨进程 `SET NX`，与 channel 的进程内去重互补）；
3. supervisor：在没有 router 心跳、且消费者组还有未投递/未确认事件时拉起 `main_router.py`，
   router 空闲退出后再次有新消息时再拉起（常驻内存由 gateway 承担）。

不做 LLM、不写业务表：那些属于 router / worker。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import redis

from bus.envelope import (
    OUTBOX_CONSUMER,
    OUTBOX_GROUP,
    OUTBOX_STREAM,
    REPLY_IDEM_PREFIX,
    ROUTER_HEARTBEAT_KEY,
    ROUTER_SPAWNING_KEY,
    ROUTER_STREAM,
    ROUTER_STREAM_MAXLEN,
    TASK_ANCHOR_TTL_S,
    event_from_redis,
    event_to_redis,
    msg_task_key,
    new_event,
    task_anchor_key,
)
from bus.stream import Bus, try_dedupe
from channel.base import wrap_user_query
from channel.factory import build_channel
from config import settings
from contracts import IncomingMessage, TZ_SHANGHAI, now_utc_iso, parse_iso, ulid
from log_rotation import rotate_all
from proc_utils import pid_alive
from store.sqlite import Store
from tools.schedule import next_run_iso, render_schedule_prompt

REPO_ROOT = Path(__file__).resolve().parent
logger = logging.getLogger("gateway")

CREATE_NEW_PROCESS_GROUP = 0x00000200
MAX_CONSECUTIVE_FAILURES = 5
RETRY_BACKOFF_S = (2, 5, 10, 20, 30)
# 连续失败到达上限后，等待这么久再重置计数重新尝试。
# 场景：MaaS 代理临时故障（multimodal download timeout），5 分钟后恢复。
FAILURE_RESET_S = 300

OUTBOX_SEND_RETRIES = 3

# `_handle` 内部对"发送"重试 3 次；这一层兜的是其余异常（事件解析、Redis 读写、
# 渠道 SDK 抛错）。个人自用场景，2 次退避足够覆盖网络抖动。
OUTBOX_HANDLE_RETRIES = 2
OUTBOX_HANDLE_BACKOFF_S = (0.5, 2.0)

# outbox 发送线程的看护间隔：`run()` 已经不会因单条消息退出，这只是兜底。
SENDER_WATCH_INTERVAL_S = 20.0

# 同一次触发（schedule_id + 当时算出的 next_run_utc）只允许被一个 gateway 实例投递。
SCHEDULE_FIRE_PREFIX = "asst:schedule:fire:"

# ReplyUser 的 products 里，这些后缀走飞书图片消息，其余走文件消息。
FEISHU_IMAGE_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tif", ".tiff"}
)


class OutboxSender(threading.Thread):
    """消费 router 写入的 outbox，真正调用渠道发送（契约 §9.1）。

    router 进程因此不再需要 `build_channel()`，冷启动不必 `import lark_oapi`。
    发送失败重试 `OUTBOX_SEND_RETRIES` 次；仍失败则删除幂等键，并向 router
    stream 写一条 `system` 事件（`kind=send_failed`）唤醒 router 告知用户。
    """

    def __init__(self, *, channel: Any, command_client: redis.Redis, read_client: redis.Redis) -> None:
        super().__init__(name="outbox-sender", daemon=True)
        self._channel = channel
        self._redis = command_client
        self._reader = read_client
        self._stop_event = threading.Event()
        self._group_ready = False
        self._dead_letters = 0

    @property
    def dead_letters(self) -> int:
        """重试耗尽后被跳过的条数（进程内累计，供日志与联调观察）。"""
        return self._dead_letters

    def _ensure_group(self) -> None:
        try:
            self._reader.xgroup_create(OUTBOX_STREAM, OUTBOX_GROUP, id="0", mkstream=True)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def _handle(self, entry_id: str, fields: dict[str, Any]) -> None:
        raw = fields.get("data")
        event = event_from_redis({"data": raw.decode() if isinstance(raw, bytes) else str(raw)})
        payload = event.payload
        chat_id = str(payload.get("chat_id") or "")
        text = str(payload.get("text") or "")
        reply_to = str(payload.get("reply_to") or "") or None
        slot = str(payload.get("idem_slot") or "")
        products = [str(item) for item in (payload.get("products") or []) if str(item).strip()]
        task_id = str(payload.get("task_id") or "")
        key = f"{REPLY_IDEM_PREFIX}{slot}" if slot else ""

        # 话题串：没有触发消息可引用的轮次（worker 回报等），引用该任务的第一条消息，
        # 让同一任务的消息在飞书里挂在同一个引用链下。
        used_anchor = False
        if not reply_to and task_id:
            try:
                reply_to = self._redis.get(task_anchor_key(task_id)) or None
                used_anchor = bool(reply_to)
            except Exception:  # noqa: BLE001 - 锚点读失败只损失引用，不损失消息
                logger.warning("读任务锚点失败 task=%s", task_id, exc_info=True)

        # gateway 重启后可能重放旧 outbox：幂等键已是真实 message_id 就跳过。
        if key:
            current = self._redis.get(key)
            if current and current != "pending":
                self._reader.xack(OUTBOX_STREAM, OUTBOX_GROUP, entry_id)
                logger.info("outbox 跳过（已发送） slot=%s message_id=%s", slot, current)
                return

        failures: list[dict[str, Any]] = []

        # 1) 正文（只有文件时允许 text 为空）
        text_ok = True
        if text.strip():
            result = None
            for attempt in range(1, OUTBOX_SEND_RETRIES + 1):
                result = self._channel.send_text(
                    chat_id=chat_id,
                    text=text,
                    reply_to_message_id=reply_to,
                )
                if result.ok:
                    break
                if attempt < OUTBOX_SEND_RETRIES:
                    self._stop_event.wait(0.3 * attempt)

            # 锚点可能已失效（消息被撤回等）：引用失败不该赔上整条消息，降级为不引用发一次。
            if used_anchor and (result is None or not result.ok):
                logger.warning("引用任务锚点发送失败，降级为不引用 task=%s", task_id)
                result = self._channel.send_text(chat_id=chat_id, text=text)

            text_ok = bool(result is not None and result.ok)
            if text_ok:
                if key:
                    # 正文已经发出去了，回填幂等键失败也不能让异常冒出去——
                    # 冒出去会被 `_dispatch` 当成"没发成功"重试，用户就会收到重复消息。
                    try:
                        self._redis.set(key, result.message_id, xx=True, ex=86400)
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "outbox 回填 message_id 失败 slot=%s（正文已发送，不回滚）", slot
                        )
                if task_id and result is not None and result.message_id:
                    # 登记话题串：第一条消息当锚点（NX），每条消息都记 message→task，
                    # 用户引用其中任何一条追问时 enqueue 据此定向路由。失败不回滚正文。
                    try:
                        self._redis.set(
                            task_anchor_key(task_id), result.message_id,
                            nx=True, ex=TASK_ANCHOR_TTL_S,
                        )
                        self._redis.set(
                            msg_task_key(result.message_id), task_id, ex=TASK_ANCHOR_TTL_S
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "登记任务话题串失败 task=%s（正文已发送，不回滚）", task_id
                        )
            else:
                error = (result.error if result else "no_result") or "send_failed"
                code = result.code if result else None
                failures.append({"item": "text", "error": error, "code": code})
                logger.error("outbox 正文发送失败 chat_id=%s code=%s error=%s", chat_id, code, error)

        # 2) 附件按顺序发送：单个失败只影响它自己，并降级为"把路径当文本发出去"
        for item in products:
            ok, error, code = self._send_product(chat_id=chat_id, item=item)
            if ok:
                logger.info("outbox 已发送附件 chat_id=%s item=%s", chat_id, item)
                continue
            logger.warning("outbox 附件发送失败 chat_id=%s item=%s error=%s", chat_id, item, error)
            failures.append({"item": item, "error": error, "code": code})
            try:
                self._channel.send_text(
                    chat_id=chat_id,
                    text=f"{item}（未能作为文件发送：{error}）",
                )
            except Exception:  # noqa: BLE001 - 降级提示失败也不能中断后续附件
                logger.warning("附件降级提示发送失败 item=%s", item, exc_info=True)

        # 3) 把失败回传 router，让模型决定怎么向用户解释
        if failures:
            if key:
                self._redis.delete(key)   # 允许重试，不留死键
            feedback = new_event(
                "system",
                "system",
                {
                    "kind": "send_failed" if not text_ok else "send_partial_failure",
                    "chat_id": chat_id,
                    "error": failures[0].get("error") or "send_failed",
                    "code": failures[0].get("code"),
                    "text_preview": text[:200],
                    "failures": failures,
                },
            )
            self._redis.xadd(
                ROUTER_STREAM,
                event_to_redis(feedback),
                maxlen=ROUTER_STREAM_MAXLEN,
                approximate=True,
            )
        self._reader.xack(OUTBOX_STREAM, OUTBOX_GROUP, entry_id)

    def _send_product(self, *, chat_id: str, item: str) -> tuple[bool, str, Optional[int]]:
        """发一个附件：URL → 文本链接；图片 → 图片消息；其它 → 文件消息。"""
        if item.lower().startswith(("http://", "https://")):
            result = self._channel.send_text(chat_id=chat_id, text=item)
            return result.ok, result.error, result.code
        path = Path(item)
        if not path.is_absolute():
            return False, "path_not_absolute", None
        if not chat_id:
            return False, "missing_chat_id", None
        try:
            if path.suffix.lower() in FEISHU_IMAGE_SUFFIXES:
                result = self._channel.send_image(chat_id=chat_id, path=str(path))
            else:
                result = self._channel.send_file(chat_id=chat_id, path=str(path))
        except Exception as exc:  # noqa: BLE001 - 单个附件异常不能中断整批
            return False, f"{type(exc).__name__}: {exc}", None
        return result.ok, result.error, result.code

    def _dispatch(self, entry_id: str, fields: dict[str, Any]) -> None:
        """处理单条 outbox 消息；任何异常都在这里收口。

        这里必须吞掉全部异常：`run()` 是常驻线程，一条消息处理失败若冒出去，
        整个发送链路会静默死亡（进程、长连接、心跳都还正常），比丢一条消息严重得多。
        """
        last: BaseException | None = None
        for attempt in range(OUTBOX_HANDLE_RETRIES + 1):
            try:
                self._handle(entry_id, fields)
                return
            except Exception as exc:  # noqa: BLE001 - 一条消息的任何异常都不能退出线程
                last = exc
                logger.error(
                    "outbox 处理异常 entry=%s（第 %d/%d 次）\n%s",
                    entry_id,
                    attempt + 1,
                    OUTBOX_HANDLE_RETRIES + 1,
                    traceback.format_exc(),
                )
                if attempt < OUTBOX_HANDLE_RETRIES:
                    self._stop_event.wait(OUTBOX_HANDLE_BACKOFF_S[attempt])
        assert last is not None
        self._drop_dead_letter(entry_id, fields, last)

    def _drop_dead_letter(self, entry_id: str, fields: dict[str, Any], exc: BaseException) -> None:
        """重试耗尽：尽力让 router 知道这条没发出去，然后 ACK 出队。

        不 ACK 的话这条会永久占住 PEL（本期没有 XAUTOCLAIM），既堵住
        `_outbox_pending()` 的判定，也让 `send_once` 永远等不到结束。
        """
        self._dead_letters += 1
        logger.critical(
            "outbox 死信 entry=%s 已跳过（累计 %d）：%s: %s",
            entry_id,
            self._dead_letters,
            type(exc).__name__,
            exc,
        )
        try:
            raw = fields.get("data")
            event = event_from_redis(
                {"data": raw.decode() if isinstance(raw, bytes) else str(raw)}
            )
            payload = event.payload
            feedback = new_event(
                "system",
                "system",
                {
                    "kind": "send_failed",
                    "chat_id": str(payload.get("chat_id") or ""),
                    "error": f"{type(exc).__name__}: {exc}",
                    "text_preview": str(payload.get("text") or "")[:200],
                    "failures": [{"item": "text", "error": "dead_letter", "code": None}],
                    "dead_letter": True,
                },
                trace_id=event.trace_id,
            )
            self._redis.xadd(
                ROUTER_STREAM,
                event_to_redis(feedback),
                maxlen=ROUTER_STREAM_MAXLEN,
                approximate=True,
            )
        except Exception:  # noqa: BLE001 - 死信通知本身失败不能再抛
            logger.error("outbox 死信回传 router 失败 entry=%s\n%s", entry_id, traceback.format_exc())
        try:
            self._reader.xack(OUTBOX_STREAM, OUTBOX_GROUP, entry_id)
        except Exception:  # noqa: BLE001
            logger.error("outbox 死信 ACK 失败 entry=%s\n%s", entry_id, traceback.format_exc())

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                if not self._group_ready:
                    self._ensure_group()
                    self._group_ready = True
                result = self._reader.xreadgroup(
                    OUTBOX_GROUP,
                    OUTBOX_CONSUMER,
                    {OUTBOX_STREAM: ">"},
                    count=10,
                    block=500,
                )
            except Exception:
                logger.warning("outbox 读取失败", exc_info=True)
                self._stop_event.wait(1.0)
                continue
            if not result:
                continue
            try:
                entries = result[0][1]
                iter(entries)
            except (IndexError, KeyError, TypeError):
                # Redis 返回结构异常时不能索引/迭代崩溃把线程带走
                logger.error("outbox 返回结构异常：%r", result)
                continue
            for entry in entries:
                if self._stop_event.is_set():
                    break
                # Redis 正常返回 (id, fields)；结构不对时只跳过这一条，不给线程殉葬的机会
                try:
                    entry_id, fields = entry
                    if not isinstance(fields, dict):
                        raise TypeError(f"fields 不是 dict: {type(fields).__name__}")
                except (TypeError, ValueError):
                    logger.error("outbox 条目结构异常，已跳过：%r", entry)
                    continue
                normalized = {
                    (k.decode() if isinstance(k, bytes) else str(k)): v for k, v in fields.items()
                }
                self._dispatch(entry_id, normalized)

    def stop(self) -> None:
        self._stop_event.set()
        # 未 start 的线程 join 会抛 RuntimeError（看护线程重建路径会遇到）
        if self.is_alive():
            self.join(timeout=2)


class RouterSupervisor(threading.Thread):
    """按需拉起 router 子进程，并在异常退出后有限次重试。"""

    def __init__(
        self,
        *,
        bus: Bus,
        command_client: redis.Redis,
        console: bool = False,
    ) -> None:
        super().__init__(name="router-supervisor", daemon=True)
        self._bus = bus
        self._redis = command_client
        self._console = console
        # 不能叫 `_stop`：`threading.Thread` 内部有同名方法，`join()` 会调用它。
        self._stop_event = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._failures = 0
        self._last_failure_at = 0.0
        self._next_attempt = 0.0
        self.spawn_count = 0
        self.last_exit_code: Optional[int] = None

    # ------------------------------------------------------------------ 状态
    def router_alive(self) -> bool:
        return bool(self._redis.exists(ROUTER_HEARTBEAT_KEY))

    def has_work(self) -> bool:
        """组内还有未投递（lag）或未确认（PEL）的事件。"""
        try:
            return self._bus.lag() > 0 or self._bus.pel_nonempty()
        except Exception:
            logger.warning("读取 stream 状态失败", exc_info=True)
            return False

    def _log_path(self) -> Path:
        day = datetime.now(TZ_SHANGHAI).strftime("%Y-%m-%d")
        return settings.logs_dir / f"router-{day}.log"

    # ------------------------------------------------------------------ 主循环
    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception:
                logger.error("supervisor tick 失败\n%s", traceback.format_exc())
            self._stop_event.wait(1.0)

    def _tick(self) -> None:
        # 1) 回收已退出的子进程
        if self._proc is not None and self._proc.poll() is not None:
            code = self._proc.returncode
            self.last_exit_code = code
            self._proc = None
            self._redis.delete(ROUTER_SPAWNING_KEY)
            if code == 0:
                self._failures = 0
                logger.info("router 正常退出（空闲）")
            else:
                self._failures += 1
                self._last_failure_at = time.monotonic()
                backoff = RETRY_BACKOFF_S[min(self._failures - 1, len(RETRY_BACKOFF_S) - 1)]
                self._next_attempt = time.monotonic() + backoff
                logger.error(
                    "router 异常退出 code=%s（连续 %d 次），%.0fs 后重试；详情见 %s",
                    code,
                    self._failures,
                    backoff,
                    self._log_path(),
                )

        if self._stop_event.is_set() or self._proc is not None:
            return
        if self._failures >= MAX_CONSECUTIVE_FAILURES:
            # 连续失败多半是环境问题（凭证/DSN/模型），但等够久可以重置重试——
            # MaaS 代理临时故障（multimodal download timeout）就属于这种场景。
            if (time.monotonic() - self._last_failure_at) < FAILURE_RESET_S:
                return
            self._failures = 0
            logger.info(
                "连续失败已满 %ds 冷却期，重置计数重新尝试拉起 router", FAILURE_RESET_S
            )
        if time.monotonic() < self._next_attempt:
            return
        if self.router_alive() or not self.has_work():
            return
        # 2) 抢拉起锁，避免多个 gateway 实例同时拉起
        if not self._redis.set(ROUTER_SPAWNING_KEY, "1", nx=True, ex=settings.spawning_lock_ttl_s):
            return

        # `-u` 让子进程日志实时进入文件；否则崩溃现场会因缓冲整段丢失。
        cmd = [settings.python_exe(), "-u", str(REPO_ROOT / "main_router.py")]
        if self._console:
            cmd.append("--console")
        log_path = self._log_path()
        try:
            with open(log_path, "ab") as log_file:
                self._proc = subprocess.Popen(
                    cmd,
                    cwd=str(REPO_ROOT),
                    env=os.environ.copy(),
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    creationflags=CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                )
            self.spawn_count += 1
            logger.info("已拉起 router pid=%s（第 %d 次），日志 %s", self._proc.pid, self.spawn_count, log_path)
        except Exception:
            self._redis.delete(ROUTER_SPAWNING_KEY)
            self._failures += 1
            self._next_attempt = time.monotonic() + 5
            logger.error("拉起 router 失败\n%s", traceback.format_exc())

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=3)
        proc = self._proc
        if proc is not None and proc.poll() is None:
            logger.info("停止 router pid=%s", proc.pid)
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                logger.warning("停止 router 失败", exc_info=True)
        self._redis.delete(ROUTER_SPAWNING_KEY)


class LogRotator(threading.Thread):
    """常驻线程：定期给 assistant 自己的日志做大小轮转（策略见 `log_rotation.py`）。

    gateway 是唯一常驻进程，所以由它兜住 gateway/router/worker 三类日志；
    被 cmd `>>` 或子进程持有的文件走 copytruncate，不需要重启任何进程。
    """

    def __init__(self) -> None:
        super().__init__(name="log-rotator", daemon=True)
        # 不能叫 `_stop`：`threading.Thread` 内部有同名方法。
        self._stop_event = threading.Event()

    def run(self) -> None:
        interval = max(int(settings.log_rotate_check_s), 5)
        while not self._stop_event.is_set():
            try:
                for path, action, before in rotate_all(in_process=True):
                    logger.warning("日志轮转 %s（%d 字节）-> %s", path, before, action)
            except Exception:
                logger.warning("日志轮转失败", exc_info=True)
            self._stop_event.wait(interval)

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=2)


class SenderWatchdog(threading.Thread):
    """看护 outbox 发送线程：意外退出就重建。

    `OutboxSender.run()` 已经不因单条消息退出（`_dispatch` 收口），这里兜的是
    其余可能：解释器级崩溃、`while` 里新增代码漏了 try、系统级异常。没有这一层时，
    线程一死就再也没人发消息，而进程/长连接/心跳全部看起来正常。
    """

    def __init__(self, *, owner: Any, interval_s: float = SENDER_WATCH_INTERVAL_S) -> None:
        super().__init__(name="sender-watchdog", daemon=True)
        self._owner = owner
        self._interval_s = interval_s
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.wait(self._interval_s):
            try:
                self._owner.ensure_sender_alive()
            except Exception:
                logger.error("看护 outbox 发送线程失败\n%s", traceback.format_exc())

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=2)


def _setup_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [gateway] %(message)s",
        stream=sys.stdout,
    )


class RedisCardStore:
    """卡片存档的 Redis 实现：发送进程写、长连接进程读，网关重启后仍能重建。

    键名 `asst:card:<message_id>`，TTL 与飞书「卡片可更新有效期」一致（14 天）。
    """

    def __init__(self, client: redis.Redis, ttl_s: float = 14 * 86400) -> None:
        self._redis = client
        self._ttl_s = int(ttl_s)

    @staticmethod
    def _key(message_id: str) -> str:
        return f"asst:card:{message_id}"

    def save(self, message_id: str, card_json: str) -> None:
        if not message_id or not card_json:
            return
        self._redis.set(self._key(message_id), card_json, ex=self._ttl_s)

    def load(self, message_id: str) -> Optional[str]:
        if not message_id:
            return None
        return self._redis.get(self._key(message_id))


class Gateway:
    def __init__(self, *, console: bool) -> None:
        self._console = console
        self._redis = redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_timeout=settings.redis_socket_timeout_s,
        )
        self._bus = Bus(self._redis)
        self._bus.ensure_router_group()
        self._channel = build_channel(
            settings,
            card_store=RedisCardStore(self._redis),
            on_card_action=self.on_card_action,
        )
        self._outbox_reader = redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_timeout=None,   # 阻塞读不能用 socket 超时
        )
        self._sender = self._new_sender()
        self._sender_watchdog = SenderWatchdog(owner=self)
        self._stopping = False
        self._supervisor = RouterSupervisor(
            bus=self._bus,
            command_client=self._redis,
            console=console,
        )
        self._store = Store(settings.db_path)
        self._store.init_schema()
        self._watchdog = TaskWatchdog(command_client=self._redis, store=self._store)
        self._scanner = ScheduleScanner(command_client=self._redis, store=self._store)
        self._log_rotator = LogRotator()

    def _new_sender(self) -> OutboxSender:
        """构造一个 outbox 发送线程（重建时复用同一套依赖）。"""
        return OutboxSender(
            channel=self._channel,
            command_client=self._redis,
            read_client=self._outbox_reader,
        )

    def ensure_sender_alive(self) -> None:
        """由 `SenderWatchdog` 周期调用：发送线程意外退出时原地重建。"""
        if self._stopping or self._sender.is_alive():
            return
        logger.critical(
            "outbox 发送线程已退出，正在重建（该线程累计死信 %d）", self._sender.dead_letters
        )
        try:
            self._sender.stop()
        except Exception:  # noqa: BLE001 - 旧线程已死，stop 失败不影响重建
            logger.error("停止旧 outbox 发送线程失败\n%s", traceback.format_exc())
        self._sender = self._new_sender()
        self._sender.start()

    # ------------------------------------------------------------------ 入队
    def _resolve_quote_task(self, message: IncomingMessage) -> tuple[str, str, str, str]:
        """解析引用回复 → (parent_id, root_id, ref_task_id, ref_task_title)。

        用户引用助手发过的任务消息追问时，这里把被引用消息映射回任务，router 才能
        把「这个呢」「继续」定向发给原 worker 而不是靠猜。映射查不到（引用的是用户
        自己的消息、或已过 TTL）就只带 parent_id/root_id，不影响入队。
        """
        parent_id = str(message.raw.get("parent_id") or "")
        root_id = str(message.raw.get("root_id") or "")
        if not parent_id:
            return "", "", "", ""
        task_id, title = "", ""
        try:
            task_id = str(self._redis.get(msg_task_key(parent_id)) or "")
            if task_id:
                session = self._store.get_session(f"worker:{task_id}")
                title = session.title if session else ""
        except Exception:  # noqa: BLE001 - 引用解析失败只损失定向，不损失消息
            logger.warning("解析引用任务失败 parent_id=%s", parent_id, exc_info=True)
        return parent_id, root_id, task_id, title

    def enqueue(self, message: IncomingMessage) -> bool:
        """把手消息写入 stream；重复消息直接丢弃。"""
        if not try_dedupe(self._redis, message.message_id, ttl_s=settings.dedupe_ttl_s):
            logger.info("重复消息，跳过 message_id=%s", message.message_id)
            return False

        parent_id, root_id, ref_task_id, ref_task_title = self._resolve_quote_task(message)
        event = new_event(
            "user_message",
            message.channel,
            {
                "channel": message.channel,
                "chat_id": message.chat_id,
                "chat_type": message.chat_type,
                "message_id": message.message_id,
                "event_id": message.event_id,
                "sender_id": message.sender_id,
                "thread_id": message.thread_id,
                "parent_id": parent_id,
                "root_id": root_id,
                "ref_task_id": ref_task_id,
                "ref_task_title": ref_task_title,
                # 用户输入固定包装（原话 + UTC+8 时间 + 附件路径）；在进入 router 之前完成，
                # 因此 JSONL 落盘的也是这份文本。
                "text": wrap_user_query(
                    message.text,
                    create_time_ms=message.create_time,
                    attachments=message.attachments,
                ),
                # 附件路径单独保留，网页端据此展示文件卡片/预览；text 里也有
                # <attachment> 标签供模型引用。
                "attachments": list(message.attachments or []),
                "create_time": message.create_time,
            },
        )
        try:
            entry_id = self._bus.xadd(event, stream=ROUTER_STREAM)
        except Exception:
            # 入队失败必须删去重键，否则这条消息会被永久丢弃。
            self._redis.delete(f"asst:dedupe:feishu:{message.message_id}")
            logger.error("写入 stream 失败\n%s", traceback.format_exc())
            return False
        logger.info(
            "入队 message_id=%s chat=%s entry=%s text=%d 字",
            message.message_id,
            message.chat_id,
            entry_id,
            len(message.text),
        )
        return True

    def on_message(self, message: IncomingMessage) -> None:
        """渠道回调：必须毫秒级返回，异常一律吞掉（飞书会按 500 重推）。"""
        try:
            self.enqueue(message)
        except Exception:
            logger.error("处理入站消息失败\n%s", traceback.format_exc())

    def on_card_action(
        self,
        *,
        text: str,
        chat_id: str,
        chat_type: str,
        dedupe_key: str,
        operator_id: str,
    ) -> None:
        """渠道回调：把一次按钮点击转成一条普通入站消息。

        `dedupe_key` 由渠道按「卡片 message_id + 回传值」算出，直接当 `message_id`
        用，既复用 Redis 幂等，也保证同一按钮重复点击只入队一次。
        """
        try:
            message = IncomingMessage(
                channel="feishu",
                chat_id=chat_id,
                chat_type=chat_type or "p2p",
                message_id=dedupe_key,
                event_id=dedupe_key,
                sender_id=operator_id,
                text=text,
                create_time=int(time.time() * 1000),
                raw={"source": "card_action", "operator_id": operator_id},
            )
            self.enqueue(message)
        except Exception:
            logger.error("处理卡片点击失败\n%s", traceback.format_exc())

    # ------------------------------------------------------------------ 运行
    def run_forever(self) -> None:
        self._sender.start()
        self._sender_watchdog.start()
        self._supervisor.start()
        self._watchdog.start()
        self._scanner.start()
        if settings.log_rotate_enabled:
            self._log_rotator.start()
        try:
            self._channel.run_forever(self.on_message)
        except KeyboardInterrupt:
            logger.info("收到中断，准备退出")
        finally:
            self._stopping = True
            self._sender_watchdog.stop()
            if settings.log_rotate_enabled:
                self._log_rotator.stop()
            self._scanner.stop()
            self._watchdog.stop()
            self._supervisor.stop()
            self._sender.stop()

    def send_once(self, text: str, *, wait_s: float = 60.0) -> int:
        """脚本化联调：入队一条控制台消息，等 router 消费完再退出。"""
        message = IncomingMessage(
            channel="console",
            chat_id="console",
            chat_type="p2p",
            message_id=ulid(),
            event_id=ulid(),
            sender_id="console",
            text=text,
            create_time=int(time.time() * 1000),
        )
        if not self.enqueue(message):
            return 1

        self._sender.start()
        self._sender_watchdog.start()
        self._supervisor.start()
        self._watchdog.start()
        deadline = time.monotonic() + wait_s
        saw_router = False
        try:
            while time.monotonic() < deadline:
                if self._supervisor.spawn_count:
                    saw_router = True
                if (
                    saw_router
                    and self._supervisor._proc is None
                    and not self._supervisor.router_alive()
                    and not self._supervisor.has_work()
                    and self._outbox_pending() == 0
                ):
                    logger.info("本轮已处理完毕")
                    return 0
                time.sleep(0.5)
            logger.error("等待 router 完成超时（%.0fs）", wait_s)
            return 5
        finally:
            self._stopping = True
            self._sender_watchdog.stop()
            self._watchdog.stop()
            self._supervisor.stop()
            self._sender.stop()

    def _outbox_pending(self) -> int:
        """outbox 里尚未发送的事件数（lag + 未 ACK）。"""
        try:
            for group in self._outbox_reader.xinfo_groups(OUTBOX_STREAM) or []:
                info = {
                    (k.decode() if isinstance(k, bytes) else str(k)): v for k, v in group.items()
                }
                if info.get("name") == OUTBOX_GROUP:
                    return int(info.get("lag") or 0) + int(info.get("pending") or 0)
        except redis.ResponseError:
            return 0
        return 0


class ScheduleScanner(threading.Thread):
    """定时任务扫描（契约 §9.3：每 `schedule_scan_interval_s` 扫一次）。

    到期行按 `dispatch` 分两条路：

    - `router`（默认）：投一条 `timer` 事件进 router stream，唤醒 router 自己决定做什么；
    - `worker`：gateway 直接 `create_session(task_kind=...)` 派 worker，跳过 router 的
      LLM 往返（记忆整理这类"动作固定"的活走这条）；worker 跑完自己把 `worker_result`
      投回 router stream，router 侧记账/汇报照旧，不需要 gateway 中转结果。

    两条路都会推进 `next_run_utc`。多 gateway 实例靠 `SET NX` 抢同一次触发（键含
    `schedule_id + next_run_utc`）；投递或派发失败会删键并保留 `next_run_utc`，下一轮重试。
    """

    def __init__(self, *, command_client: redis.Redis, store: Store) -> None:
        super().__init__(name="schedule-scanner", daemon=True)
        self._redis = command_client
        self._store = store
        self._stop_event = threading.Event()
        # SessionService 首次直发时才构造：它会 import langchain，不该拖慢 gateway 冷启动。
        self._sessions: Any = None

    def _session_service(self) -> Any:
        if self._sessions is None:
            from tools.sessions import SessionService

            self._sessions = SessionService(
                store=self._store,
                bus=Bus(self._redis),
                redis_client=self._redis,
                settings=settings,
                repo_root=Path(__file__).resolve().parent,
                checkpointer=None,   # 直发只负责创建，不读 checkpoint
            )
        return self._sessions

    def _fire_worker(
        self, record: Any, *, now_dt: datetime, next_iso: str | None, key: str
    ) -> None:
        """dispatch=worker：直接派 worker，不经过 router。失败则删锁等下一轮。"""
        kind = (record.task_kind or "").strip()
        if not kind:
            logger.error("调度 %s 直发 worker 但缺少 task_kind，本轮跳过", record.id)
            self._store.update_schedule_after_run(
                record.id, next_run_utc=next_iso, ran_at_utc=now_utc_iso()
            )
            return
        try:
            service = self._session_service()
        except Exception:
            self._redis.delete(key)
            logger.error("调度 %s 直发 worker 失败：SessionService 不可用", record.id, exc_info=True)
            return
        prompt = render_schedule_prompt(record.prompt, at=now_dt)
        title = render_schedule_prompt(record.title, at=now_dt) if record.title else None
        try:
            result = service.create_session(prompt, title=title, task_kind=kind)
        except Exception as exc:
            self._redis.delete(key)
            logger.error("调度 %s 直发 worker 异常：%s", record.id, exc, exc_info=True)
            return
        if not result.get("ok"):
            self._redis.delete(key)
            logger.error(
                "调度 %s 直发 worker 失败：%s", record.id, result.get("message") or result
            )
            return
        self._store.update_schedule_after_run(
            record.id, next_run_utc=next_iso, ran_at_utc=now_utc_iso()
        )
        logger.info(
            "调度触发 %s → 直发 worker task=%s kind=%s；下一次：%s",
            record.id, result.get("task_id"), kind, next_iso or "无（一次性任务完成）",
        )

    def _tick(self) -> None:
        now = now_utc_iso()
        now_dt = parse_iso(now)
        for record in self._store.list_due_schedules(now, limit=20):
            key = f"{SCHEDULE_FIRE_PREFIX}{record.id}:{record.next_run_utc}"
            if not self._redis.set(key, "1", nx=True, ex=86400):
                continue   # 另一个 gateway 已经抢到这次触发
            late_s = (now_dt - parse_iso(record.next_run_utc or now)).total_seconds()
            next_iso = next_run_iso(record, after=now_dt)
            if late_s > record.misfire_grace_s and record.catch_up != "once":
                logger.warning(
                    "调度 %s 迟到 %.0fs 超过宽限 %ss，跳过本次触发（下一次 %s）",
                    record.id, late_s, record.misfire_grace_s, next_iso or "无",
                )
                self._store.update_schedule_after_run(record.id, next_run_utc=next_iso, ran_at_utc=now)
                continue
            if str(record.dispatch or "router").strip().lower() == "worker":
                self._fire_worker(record, now_dt=now_dt, next_iso=next_iso, key=key)
                continue
            event = new_event(
                "timer",
                "scheduler",
                {
                    "schedule_id": record.id,
                    "scheduled_at": record.next_run_utc or "",
                    "prompt": record.prompt,
                },
            )
            try:
                self._redis.xadd(
                    ROUTER_STREAM,
                    event_to_redis(event),
                    maxlen=ROUTER_STREAM_MAXLEN,
                    approximate=True,
                )
            except Exception:
                self._redis.delete(key)
                logger.error("调度 %s 投递失败，保留到期时间等下一轮重试", record.id, exc_info=True)
                continue
            self._store.update_schedule_after_run(record.id, next_run_utc=next_iso, ran_at_utc=now)
            logger.info(
                "调度触发 %s（迟到 %.0fs）→ timer 事件；下一次：%s",
                record.id, late_s, next_iso or "无（一次性任务完成）",
            )

    def run(self) -> None:
        interval = max(1, int(settings.schedule_scan_interval_s))
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception:
                logger.warning("调度扫描失败", exc_info=True)
            self._stop_event.wait(interval)

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=2)


class TaskWatchdog(threading.Thread):
    """worker 巡检（设计文档 §5.7.3）。

    每 `watch_scan_interval_s` 扫一次 `status='running'` 的会话：

    - 进程不在 → `process_gone`；
    - 进程在但 `last_seen` 超过 `stall_minutes` → `stalled`。

    命中后写 `task_watch`（主键去重，只有 `first` 才提醒），再往 router stream
    写一条 `system/kind=task_watch` 事件，让 router 去问用户"重试还是放弃"。
    **绝不自动重派**，也不直接给用户发消息（用户出口仍是 ReplyUser）。
    """

    def __init__(self, *, command_client: redis.Redis, store: Store) -> None:
        super().__init__(name="task-watchdog", daemon=True)
        self._redis = command_client
        self._store = store
        self._stop_event = threading.Event()

    def _task_chat_id(self, task_id: str) -> str:
        path = settings.workers_dir / task_id / "task.json"
        try:
            return str(json.loads(path.read_text(encoding="utf-8")).get("chat_id") or "")
        except Exception:  # noqa: BLE001 - 任务目录可能还没落盘
            return ""

    def _detect(self, session: Any) -> str:
        if not pid_alive(session.pid):
            return "process_gone"
        beat = session.last_seen or session.updated_at
        try:
            beat_dt = datetime.fromisoformat(str(beat))
        except (TypeError, ValueError):
            return ""
        if beat_dt.tzinfo is None:
            beat_dt = beat_dt.replace(tzinfo=TZ_SHANGHAI)
        stalled_s = (datetime.now(timezone.utc) - beat_dt.astimezone(timezone.utc)).total_seconds()
        return "stalled" if stalled_s > settings.stall_minutes * 60 else ""

    def _tick(self) -> None:
        for session in self._store.list_sessions(status="running", limit=200):
            reason = self._detect(session)
            if not reason:
                continue
            if self._store.mark_watch(session.id, reason) != "first":
                continue
            task_id = session.id.split(":", 1)[1] if ":" in session.id else session.id
            chat_id = self._task_chat_id(task_id)
            text = (
                f"任务 {task_id} 疑似卡住（原因：{reason}）。"
                "请询问用户：要重试还是放弃？不要自动重派。"
            )
            event = new_event(
                "system",
                "system",
                {
                    "kind": "task_watch",
                    "task_id": task_id,
                    "title": session.title,
                    "reason": reason,
                    "chat_id": chat_id,
                    "text": text,
                },
                trace_id=session.id,
            )
            self._redis.xadd(
                ROUTER_STREAM,
                event_to_redis(event),
                maxlen=ROUTER_STREAM_MAXLEN,
                approximate=True,
            )
            logger.warning("巡检提醒 task=%s reason=%s chat=%s", task_id, reason, chat_id)

    def run(self) -> None:
        interval = max(5, int(settings.watch_scan_interval_s))
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception:
                logger.warning("巡检失败", exc_info=True)
            self._stop_event.wait(interval)

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=2)


def main() -> int:
    parser = argparse.ArgumentParser(description="gateway 进程")
    parser.add_argument("--console", action="store_true", help="用控制台渠道（stdin/stdout）")
    parser.add_argument("--send", metavar="TEXT", help="脚本化联调：入队一条消息并等待结果后退出")
    parser.add_argument("--wait", type=float, default=60.0, help="--send 的最长等待秒数")
    args = parser.parse_args()

    if args.console or args.send:
        settings.channel_kind = "console"
    _setup_logging()
    settings.ensure_dirs()
    logger.info("启动 pid=%s channel=%s", os.getpid(), settings.channel_kind)

    gateway = Gateway(console=settings.channel_kind == "console")
    if args.send:
        return gateway.send_once(args.send, wait_s=args.wait)
    gateway.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
