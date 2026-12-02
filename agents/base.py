"""Agent 装配公共件（M0 主线）。"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Sequence

import httpx
from langchain.agents import create_agent
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI

from agents.context import last_llm_reasoning
from config import Settings

# 日志截断上限（字）：防止单条日志被工具大输出撑爆，同时保留头部的关键信息。
_LOG_CLIP_ARGS = 400
_LOG_CLIP_REPLY = 800
_LOG_CLIP_REASONING = 1200
_LOG_CLIP_TOOL_RESULT = 600


def message_text(message: Any) -> str:
    """把一条消息的内容抽成纯文本。

    内容块可能是 `str` 或 `list[str | dict]`（多模态 / 工具块）；这里只拼接
    `text` 类块，其它块（图片等）忽略，避免把 base64 塞进回复。
    """
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in ("text", "output_text"):
                parts.append(str(block.get("text", "")))
        return "\n".join(part for part in parts if part).strip()
    return str(content).strip()


def last_ai_text(messages: Sequence[Any]) -> str:
    """取最后一条 AI 消息的文本；没有 AI 消息时返回空串。"""
    for message in reversed(list(messages)):
        if isinstance(message, AIMessage) or getattr(message, "type", "") == "ai":
            return message_text(message)
    return ""


# httpx 响应钩子与 LangGraph 的模型节点不一定在同一个线程里执行，
# ContextVar 在跨线程时可能读不到；这里用进程内缓冲兜底（一个 agent 进程
# 同一时刻只跑一次模型调用，不需要按请求区分）。
_REASONING_LOCK = threading.Lock()
_REASONING_PARTS: list[str] = []


def _remember_reasoning(data: Any) -> None:
    parts: list[str] = []
    for choice in (data or {}).get("choices") or []:
        message = choice.get("message") or {}
        reasoning = message.get("reasoning_content") or message.get("reasoning")
        if reasoning:
            parts.append(str(reasoning))
    if parts:
        text = "\n".join(parts)
        last_llm_reasoning.set(text)
        with _REASONING_LOCK:
            _REASONING_PARTS.append(text)


def _take_reasoning() -> str:
    with _REASONING_LOCK:
        buffered = "\n".join(_REASONING_PARTS).strip()
        _REASONING_PARTS.clear()
    return buffered or (last_llm_reasoning.get() or "").strip()


def _capture_reasoning(response: httpx.Response) -> None:
    """httpx 同步响应钩子：从 chat/completions 原始 JSON 里抢救 `reasoning_content`。

    langchain-openai 1.7.4 转 AIMessage 时会丢弃该字段（契约 §14-46），要看到
    模型思考只能在这里截获。解析失败不影响请求本身。
    """
    try:
        if "/chat/completions" not in str(response.request.url):
            return
        if "json" not in response.headers.get("content-type", ""):
            return
        # 钩子触发时 body 尚未读取，必须先 read()（openai SDK 随后会再读，幂等）。
        response.read()
        _remember_reasoning(response.json())
    except Exception:
        pass


async def _capture_reasoning_async(response: httpx.Response) -> None:
    """异步客户端版本；agent 在 async 路径调用模型时也要能截获。"""
    try:
        if "/chat/completions" not in str(response.request.url):
            return
        if "json" not in response.headers.get("content-type", ""):
            return
        await response.aread()
        _remember_reasoning(response.json())
    except Exception:
        pass


class ReasoningChatOpenAI(ChatOpenAI):
    """ChatOpenAI + 第三方 reasoning_content 保留。

    langchain-openai 在流式 chunk 里会丢掉厂商的 ``reasoning_content``；
    agent 走 graph.stream 时模型实际走的是流式接口，因此只靠 httpx 的
    非流式响应钩子看不到思考过程。这里在 chunk 转换后把思维片段塞回
    ``additional_kwargs``，最终 AIMessage/checkpoint 就能保留完整的 reasoning。
    """

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type,
        base_generation_info: dict[str, Any] | None,
    ):
        result = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if result is None:
            return result
        try:
            choices = chunk.get("choices") or []
            delta = (choices[0] or {}).get("delta") if choices else {}
            reasoning = (delta or {}).get("reasoning_content") or (delta or {}).get("reasoning")
            if reasoning:
                existing = str(result.message.additional_kwargs.get("reasoning_content") or "")
                result.message.additional_kwargs["reasoning_content"] = existing + str(reasoning)
        except Exception:
            pass
        return result

    def _get_request_payload(self, input_: Any, *, stop: list[str] | None = None, **kwargs: Any) -> dict:
        """把历史 AIMessage 的 reasoning_content 回传给支持思考的端点。

        官方 ChatOpenAI 只按 OpenAI 标准字段构造请求，会丢掉 reasoning_content；
        DeepSeek/Ark 的 Agent 多轮工具调用需要把上一轮 assistant 的思考内容
        原样带回，否则推理链会断。这里只在 assistant 消息上补该字段。
        """
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        try:
            messages = self._convert_input(input_).to_messages()
            for lc_message, request_message in zip(messages, payload.get("messages") or []):
                if not isinstance(lc_message, AIMessage):
                    continue
                if request_message.get("role") != "assistant":
                    continue
                kwargs_dict = getattr(lc_message, "additional_kwargs", None) or {}
                reasoning = str(
                    kwargs_dict.get("reasoning_content") or kwargs_dict.get("reasoning") or ""
                ).strip()
                if reasoning:
                    request_message["reasoning_content"] = reasoning
        except Exception:
            # 回传失败不能影响正常请求；最坏退化为原来的无 reasoning 请求。
            pass
        return payload


def build_chat_model(settings: Settings) -> ChatOpenAI:
    kwargs: dict[str, Any] = {
        "model": settings.llm_model,
        "base_url": settings.llm_base_url or None,
        "api_key": settings.llm_api_key or "not-set",
        "temperature": 0,
    }
    extra_body: dict[str, Any] = {}
    if settings.llm_thinking_disabled:
        # `thinking.type=disabled` 在直连端点实测生效（reasoning_tokens 归零）。
        extra_body["thinking"] = {"type": "disabled"}
    elif settings.llm_reasoning_effort.strip():
        # 思考保持开启，只压低档位；留空表示不发该字段，避免给其他端点塞脏参数。
        extra_body["reasoning_effort"] = settings.llm_reasoning_effort.strip()
    if extra_body:
        kwargs["extra_body"] = extra_body
    if not settings.llm_thinking_disabled:
        # 思考开启时挂 httpx 钩子截获非流式响应里的 reasoning_content；
        # 流式 chunk 由 ReasoningChatOpenAI 另外保留。
        # httpx 默认 trust_env=True，环境代理行为不变。
        kwargs["http_client"] = httpx.Client(event_hooks={"response": [_capture_reasoning]})
        kwargs["http_async_client"] = httpx.AsyncClient(event_hooks={"response": [_capture_reasoning_async]})
    return ReasoningChatOpenAI(**kwargs)


def build_agent(
    *,
    settings: Settings,
    tools: Sequence[Any],
    system_prompt: str,
    checkpointer: Any = None,
    middleware: Sequence[Any] = (),
    name: str = "agent",
):
    return create_agent(
        model=build_chat_model(settings),
        tools=list(tools),
        system_prompt=system_prompt,
        middleware=list(middleware),
        checkpointer=checkpointer,
        name=name,
    )


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"…（截断，共 {len(text)} 字）"


def _fmt_args(args: Any) -> str:
    try:
        return json.dumps(args, ensure_ascii=False, default=str)
    except Exception:
        return str(args)


def _log_stream_message(logger: logging.Logger, node: str, message: Any) -> None:
    """把流式产出的单条消息写成人类可读的日志。"""
    lines: list[str] = []
    if getattr(message, "type", "") == "ai":
        # 思考内容由 httpx 钩子截获（langchain-openai 会丢弃，契约 §14-46），读走即清空。
        reasoning = _take_reasoning()
        last_llm_reasoning.set("")
        if not reasoning:
            kwargs = getattr(message, "additional_kwargs", None) or {}
            reasoning = str(kwargs.get("reasoning_content") or kwargs.get("reasoning") or "").strip()
        if reasoning:
            # 同步写回 AIMessage：checkpoint、transcript 和前端消息视图都能读到；
            # langchain-openai 不会把它回传到下一次 chat/completions 请求。
            try:
                message.additional_kwargs["reasoning_content"] = reasoning
            except Exception:
                pass
            lines.append(f"思考：{_clip(reasoning, _LOG_CLIP_REASONING)}")
        for call in getattr(message, "tool_calls", None) or []:
            if isinstance(call, dict):
                name, args = str(call.get("name") or "?"), call.get("args")
            else:
                name, args = str(getattr(call, "name", "?")), getattr(call, "args", None)
            lines.append(f"工具调用 {name} args={_clip(_fmt_args(args), _LOG_CLIP_ARGS)}")
        reply = message_text(message)
        if reply:
            lines.append(f"回复：{_clip(reply, _LOG_CLIP_REPLY)}")
        usage = getattr(message, "usage_metadata", None)
        if usage:
            lines.append(
                "用量：输入 %s / 输出 %s / 总 %s tokens"
                % (usage.get("input_tokens"), usage.get("output_tokens"), usage.get("total_tokens"))
            )
        if lines:
            logger.info("[%s] 模型产出\n%s", node, "\n".join(lines))
    elif getattr(message, "type", "") == "tool":
        name = str(getattr(message, "name", "") or "?")
        status = str(getattr(message, "status", "") or "success")
        logger.info(
            "[%s] 工具完成 %s status=%s 结果：%s",
            node,
            name,
            status,
            _clip(message_text(message), _LOG_CLIP_TOOL_RESULT),
        )


def stream_agent_steps(
    graph: Any,
    inputs: dict[str, Any],
    config: dict[str, Any],
    *,
    logger: logging.Logger,
) -> list[Any]:
    """以 `stream_mode="updates"` 跑 agent，把每一步实时写日志（替代黑盒 invoke）。

    每次模型调用产出一条 AIMessage（思考 / 工具调用及参数 / 回复 / 用量），
    每次工具执行产出一条 ToolMessage（工具名 / 状态 / 结果摘要），逐条落日志。
    返回本轮累计的全部消息，与 `graph.invoke(...).messages` 等价，调用方继续用
    `last_ai_text` / 工具名统计处理。
    """
    messages: list[Any] = []
    for chunk in graph.stream(inputs, config, stream_mode="updates"):
        for node, payload in (chunk or {}).items():
            delta = (payload or {}).get("messages") or []
            for message in delta:
                messages.append(message)
                try:
                    _log_stream_message(logger, node, message)
                except Exception:
                    logger.warning("日志渲染失败（不影响执行）", exc_info=True)
    return messages
