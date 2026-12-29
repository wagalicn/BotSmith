"""
运行时：把配置组装成一个跑起来的Agent

分两层：
- MessagePipeline  一条消息进来该怎么处理，纯逻辑，不碰企微 SDK，可单测
- run_bot          把 pipeline 接到企微长连接上，处理事件注册和流式回复

这样拆是因为消息处理的分支不少（身份校验、空消息、重置词、hook 拦截、
LLM、异常降级），全塞在 SDK 回调里没法测。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from botkit import artifact_links
from botkit.config import BotConfig, DiscoveredBot, discover_api_bots
from botkit.context import build_context, make_summarizer, sanitize_tool_messages
from botkit.llm.base import TokenUsage
from botkit.engine import BotEngine, IdentityRejected, identity_matches
from botkit.hooks import HookContext, Hooks, TurnStats, load_hooks
from botkit.llm import create_backend
from botkit.logging_setup import setup_logging
from botkit.local_tools import build_local_tools
from botkit.mcp_client import McpToolClient
from botkit.session import SessionStore
from botkit.usage import UsageStore

logger = logging.getLogger("botkit.runtime")

ProgressCallback = Callable[[str], Awaitable[None]]
# 纯观测回调：每次工具调用后拿到 (工具名, 实际参数, 结果)。仅预览测试用。
ToolCallObserver = Callable[[str, "dict[str, Any]", str], Awaitable[None]]

# 消息开头的 @Agent。只去掉开头连续的 @xxx，不动正文里的 @
# —— 正文里可能有邮箱（zhang@example.com）或 @同事，全局删会把内容吃掉。
_LEADING_MENTION = re.compile(r"^\s*(?:@[^\s@]+\s*)+")


def strip_mention(text: str) -> str:
    """去掉消息开头的 @Agent"""
    return _LEADING_MENTION.sub("", text or "").strip()


# 回复的来源，方便测试和日志区分走了哪条分支
KIND_IDENTITY_INVALID = "identity_invalid"
KIND_EMPTY = "empty_input"
KIND_RESET = "reset"
KIND_INTERCEPT = "intercept"
KIND_HOOK = "hook"
KIND_LLM = "llm"
KIND_ERROR = "error"


@dataclass
class Reply:
    """一次消息处理的产物"""

    text: str
    kind: str
    # 本轮新写或改过的产出物（local_artifacts_since 的原始记录，还没生成下载链接）。
    # 只有进了 LLM 且用了本地写文件工具时才有。
    artifacts: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Prepared:
    """前置流程（身份/空/重置/拦截）通过后，进 LLM 需要的上下文"""

    identity: str
    content: str
    ctx: "HookContext"
    session_key: str


class MessagePipeline:
    """一条文本消息的处理流程"""

    def __init__(
        self,
        config: BotConfig,
        engine: BotEngine,
        sessions: SessionStore,
        hooks: Hooks | None = None,
        usage_store: UsageStore | None = None,
    ):
        self.config = config
        self.engine = engine
        self.sessions = sessions
        self.hooks = hooks or Hooks()
        # 用量落盘：默认按 bot 目录建 JSONL store（无条件内置）。
        # 传 None 走默认；测试里可注入别的实现或假时钟。
        self.usage_store = usage_store or UsageStore.from_config(config.bot_dir)

    # -- 身份 --------------------------------------------------------------

    @staticmethod
    def wecom_userid(frame: dict[str, Any]) -> str:
        return ((frame.get("body") or {}).get("from") or {}).get("userid") or ""

    async def resolve_identity(self, frame: dict[str, Any]) -> str | None:
        """
        算出当前用户的身份。

        source=wecom_userid 时用企微 userid，但如果 bot 实现了
        resolve_identity hook（比如 userid 需要映射成 OA 工号），优先用 hook 的结果。
        source=hook 时完全由 hook 决定，hook 没实现或返回 None 就是解析失败。
        """
        source = self.config.identity.source

        if self.hooks.has("resolve_identity"):
            resolved = await self.hooks.resolve_identity(frame)
            if resolved:
                return resolved
            if source == "hook":
                return None
            logger.warning(
                "resolve_identity hook 没给出身份，回退到企微 userid"
            )
        elif source == "hook":
            logger.error(
                "identity.source 配成了 hook，但 %s 里没有实现 resolve_identity",
                self.hooks.source,
            )
            return None

        return self.wecom_userid(frame)

    # -- 前置流程（流式/非流式共用）----------------------------------------

    async def authorize(self, frame: dict[str, Any]) -> tuple[str, str] | str:
        """
        只做身份解析和校验（收文件、图片时用，先过这一关才去下载）。
        通过返回 (身份, 会话 key)；不通过返回要回复给用户的话。
        """
        identity = await self.resolve_identity(frame)
        if identity is None or not identity_matches(identity, self.config.identity.pattern):
            logger.warning(
                "身份校验未通过，不接收文件。企微 userid=%r 解析后身份=%r",
                self.wecom_userid(frame),
                identity,
            )
            return self.config.messages.identity_invalid
        return identity, self.sessions.key_for(frame)

    async def _prepare(
        self, frame: dict[str, Any], *, has_images: bool = False
    ) -> tuple[Reply | None, _Prepared | None]:
        """
        进 LLM 之前的通用处理：身份解析校验、空消息、重置指令、配置拦截、
        hook 拦截。命中任何一条就返回 (提前回复 Reply, None)；全部通过就返回
        (None, _Prepared)。handle 和 handle_stream 共用，保证两条路径前置行为一致。
        """
        body = frame.get("body") or {}
        raw_userid = self.wecom_userid(frame)
        content = strip_mention((body.get("text") or {}).get("content", ""))
        chattype = body.get("chattype") or ""
        session_key = self.sessions.key_for(frame)
        msgs = self.config.messages

        logger.info(
            "收到消息 [%s] userid=%s 会话=%s: %s",
            chattype,
            raw_userid,
            session_key,
            content,
        )

        # 1. 身份解析与校验
        identity = await self.resolve_identity(frame)
        if identity is None:
            logger.warning(
                "身份解析失败，拒绝处理。企微 userid=%r identity.source=%s",
                raw_userid,
                self.config.identity.source,
            )
            return Reply(msgs.identity_invalid, KIND_IDENTITY_INVALID), None

        if not identity_matches(identity, self.config.identity.pattern):
            logger.warning(
                "身份校验未通过，拒绝处理。企微 userid=%r 解析后身份=%r 期望格式=%s",
                raw_userid,
                identity,
                self.config.identity.pattern,
            )
            return Reply(msgs.identity_invalid, KIND_IDENTITY_INVALID), None

        ctx = HookContext(
            identity=identity,
            session_key=session_key,
            config=self.config,
            logger=logger,
            frame=frame,
        )

        # 2. 空消息（只发了图片、没写字的不算空）
        if not content:
            if not has_images:
                return Reply(msgs.empty_input, KIND_EMPTY), None
            from botkit.wecom_media import IMAGE_ONLY_TEXT

            content = IMAGE_ONLY_TEXT

        # 3. 重置指令
        if content in msgs.reset_keywords:
            self.sessions.clear(session_key)
            logger.info("已清空会话 %s", session_key)
            return Reply(msgs.reset_done, KIND_RESET), None

        # 4. 配置式前置拦截：命中 intercepts 规则就直接回固定文案，不进 LLM。
        for rule in self.config.intercepts:
            if rule.hit(content):
                logger.info("命中 intercepts 规则，未进入 LLM：%s", content)
                return Reply(rule.reply, KIND_INTERCEPT), None

        # 5. hook 前置拦截：命中就不进 LLM
        intercepted = await self.hooks.on_message(content, ctx)
        if intercepted is not None:
            logger.info("on_message hook 拦截了本条消息，未进入 LLM")
            return Reply(intercepted, KIND_HOOK), None

        return None, _Prepared(
            identity=identity,
            content=content,
            ctx=ctx,
            session_key=session_key,
        )

    # -- 主流程 ------------------------------------------------------------

    async def _fire_usage_hook(
        self,
        captured: dict[str, Any],
        ctx: HookContext,
        *,
        identity: str | None,
        question: str,
        request_id: str,
        started_at: float,
        source: str,
        success: bool,
        error: str = "",
    ) -> None:
        """
        组装 TurnStats 并触发 on_usage hook。

        captured 是 engine 回调塞进来的 {usage, tool_calls}；没进 LLM（前置拦截）
        或 engine 没回调时 captured 为空，这轮没有真实消耗，就不记录也不触发 hook。

        组装好 TurnStats 后：先落盘（骨架保底，本地留痕），再触发 on_usage hook
        （外部上报，业务侧自理）。两者独立——写盘失败由 UsageStore 吞掉，hook 出错
        由 Hooks.on_usage 吞掉，互不影响，也都不影响已给用户的回复。
        """
        if "usage" not in captured:
            return
        usage = captured["usage"]
        stats = TurnStats(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            model=self.config.llm.model,
            tool_calls=captured.get("tool_calls", 0),
            elapsed_ms=int((time.monotonic() - started_at) * 1000),
            identity=identity,
            question=question,
            source=source,
            success=success,
            error=error,
            agent_name=self.config.name,
            request_id=request_id,
        )
        # 先写盘（保底），再触发外部上报 hook。顺序固定：本地账优先。
        self.usage_store.record(stats)
        await self.hooks.on_usage(stats, ctx)

    async def handle(
        self,
        frame: dict[str, Any],
        on_progress: ProgressCallback | None = None,
        on_tool_call: ToolCallObserver | None = None,
        source: str = "",
        images: list[dict[str, str]] | None = None,
        image_paths: list[str] | None = None,
    ) -> Reply:
        """
        处理一条文本消息，返回该发给用户的内容。

        images 是这条消息附带的图片（{"mime", "b64"}，已校验），只交给模型看这一轮；
        存进历史的是一句「附图」说明（image_paths 是存档位置），不存图片本身，
        否则每轮都要重发几 MB 的图片。

        这个方法不抛异常：任何问题都转成 messages.error 的回复，
        Agent宁可说"出错了"也不能装死。
        """
        msgs = self.config.messages

        # 1-5. 身份校验 / 空消息 / 重置 / 拦截（和流式共用一套前置逻辑）
        early, prepared = await self._prepare(frame, has_images=bool(images))
        if early is not None:
            return early
        assert prepared is not None  # early 为 None 时 prepared 必非空
        identity = prepared.identity
        content = prepared.content
        ctx = prepared.ctx
        session_key = prepared.session_key
        raw_userid = self.wecom_userid(frame)

        # 6. 进 LLM
        if on_progress:
            await on_progress(msgs.thinking)

        history, extra, pre_usage, turn_log = await self._prepare_context(session_key)

        # 用量统计：engine 收尾时把 (usage, tool_calls) 塞进 captured，
        # 本方法随后组装 TurnStats 触发 on_usage hook。
        request_id = f"req-{uuid.uuid4().hex[:12]}"
        started_at = time.monotonic()
        # 墙上时钟：产出物索引里记的是 time.time()，用它圈出「本轮写的」文件
        turn_started = time.time()
        captured: dict[str, Any] = {}
        if pre_usage:
            # 做滚动摘要额外花的 token 也算进本轮用量
            captured["usage"] = pre_usage
            captured["tool_calls"] = 0

        async def _grab_usage(usage, tool_calls) -> None:
            captured["usage"] = usage + pre_usage if pre_usage else usage
            captured["tool_calls"] = tool_calls

        if images:
            extra = {**extra, "images": images}

        try:
            reply = await self.engine.chat(
                content,
                identity=identity,
                history=history,
                on_progress=on_progress,
                hook_context=ctx,
                on_tool_call=on_tool_call,
                on_usage=_grab_usage,
                **extra,
            )
        except IdentityRejected:
            # 上面已经校验过，走到这里说明配置或代码有问题
            logger.exception("引擎拒绝了身份，这不该发生")
            return Reply(msgs.identity_invalid, KIND_IDENTITY_INVALID)
        except BaseExceptionGroup as eg:
            # TaskGroup 里的异常会被包成组，只打组本身看不出真正的错
            _log_exception_group(eg)
            await self._fire_usage_hook(
                captured, ctx, identity=identity, question=content,
                request_id=request_id, started_at=started_at, source=source,
                success=False, error="exception_group",
            )
            return Reply(msgs.error, KIND_ERROR)
        except Exception as e:
            logger.exception("处理消息时出错")
            await self._fire_usage_hook(
                captured, ctx, identity=identity, question=content,
                request_id=request_id, started_at=started_at, source=source,
                success=False, error=type(e).__name__,
            )
            return Reply(msgs.error, KIND_ERROR)

        await self._fire_usage_hook(
            captured, ctx, identity=identity, question=content,
            request_id=request_id, started_at=started_at, source=source,
            success=True,
        )

        # 配置式回复加工：给 LLM 正常回复追加固定后缀（署名等）。
        # 先于 before_reply hook —— 配置是常规手段，hook 可再改写。
        suffix = msgs.reply_suffix
        if suffix and reply:
            reply = reply + suffix

        reply = await self.hooks.before_reply(reply, ctx)

        # 7. 存历史，供下一轮做上下文。图片本身不进历史，只留一句说明
        saved_content = content
        if images:
            where = "、".join(image_paths or [])
            saved_content = (
                f"{content}\n[附图 {len(images)} 张"
                + (f"，已存为 {where}" if where else "")
                + "；图片只在这一轮发给过模型]"
            )
        self._save_turn(session_key, saved_content, reply, turn_log)
        logger.info(
            "已回复 userid=%s，会话 %s 现有 %d 轮历史",
            raw_userid,
            session_key,
            self.sessions.turn_count(session_key),
        )
        return Reply(
            reply, KIND_LLM, artifacts=self._turn_artifacts(session_key, turn_started)
        )

    async def _prepare_context(
        self, session_key: str
    ) -> tuple[list[dict[str, Any]], dict[str, Any], "TokenUsage | None", list | None]:
        """
        这一轮要带给模型的历史，以及传给 engine 的额外参数。
        返回 (history, 额外参数, 做摘要花的用量, 记录本轮工具调用的列表或 None)。

        群机器人模式（不按 token 管、不记工具调用）就是原来的 get_history，
        不给 engine 传任何新参数，行为和以前完全一样。
        """
        s = self.config.session
        if not s.context_tokens and not s.keep_tool_history:
            return self.sessions.get_history(session_key), {}, None, None

        backend = getattr(self.engine, "backend", None)
        result = await build_context(
            self.sessions,
            session_key,
            context_tokens=s.context_tokens,
            summarize=s.summarize,
            summarizer=make_summarizer(backend) if s.summarize and backend else None,
        )
        extra: dict[str, Any] = {}
        if result.summary:
            extra["summary"] = result.summary
        turn_log: list | None = None
        if s.keep_tool_history:
            turn_log = []
            extra["turn_log"] = turn_log
        return result.history, extra, (result.usage or None), turn_log

    def _save_turn(
        self, session_key: str, content: str, reply: str, turn_log: list | None
    ) -> None:
        """存这一轮。有工具调用记录时一并存（整理、截短、校验成对之后）"""
        tool_messages = sanitize_tool_messages(turn_log) if turn_log else []
        if tool_messages:
            self.sessions.append_turn(session_key, content, reply, tool_messages)
        else:
            self.sessions.append_turn(session_key, content, reply)

    def _turn_artifacts(self, session_key: str, since: float) -> list[dict[str, Any]]:
        """本轮新写或改过的产出物。查询失败只记日志，不能影响回复。"""
        fn = getattr(getattr(self.engine, "mcp", None), "local_artifacts_since", None)
        if not callable(fn):
            return []
        try:
            return fn(session_key, since)
        except Exception:
            logger.warning("查询本轮产出物失败，回复里不带产出物", exc_info=True)
            return []

    async def handle_stream(
        self,
        frame: dict[str, Any],
        on_progress: ProgressCallback | None = None,
        on_tool_call: ToolCallObserver | None = None,
        source: str = "",
        on_artifacts: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
    ) -> AsyncIterator[tuple[str, str]]:
        """
        handle 的流式版本（SSE 用）。逐段 yield (kind, text_piece)。

        前置流程（身份/空/重置/拦截）和 handle 完全一致——命中时作为单段
        yield 出去（kind 为对应类型，如 identity_invalid/empty_input/reset/
        intercept/hook）；真正进 LLM 时逐 token yield (KIND_LLM, token)。

        和 handle 一样不抛异常：进 LLM 阶段出错转成一段 (KIND_ERROR, 文案)。
        reply_suffix / before_reply / 存历史 在流结束时统一处理（基于累积的
        完整文本），语义和 handle 对齐。
        """
        msgs = self.config.messages

        early, prepared = await self._prepare(frame)
        if early is not None:
            yield early.kind, early.text
            return
        assert prepared is not None
        identity = prepared.identity
        content = prepared.content
        ctx = prepared.ctx
        session_key = prepared.session_key
        raw_userid = self.wecom_userid(frame)

        if on_progress:
            await on_progress(msgs.thinking)

        history, extra, pre_usage, turn_log = await self._prepare_context(session_key)

        request_id = f"req-{uuid.uuid4().hex[:12]}"
        started_at = time.monotonic()
        turn_started = time.time()
        captured: dict[str, Any] = {}
        if pre_usage:
            captured["usage"] = pre_usage
            captured["tool_calls"] = 0

        async def _grab_usage(usage, tool_calls) -> None:
            captured["usage"] = usage + pre_usage if pre_usage else usage
            captured["tool_calls"] = tool_calls

        parts: list[str] = []
        try:
            async for piece in self.engine.chat_stream(
                content,
                identity=identity,
                history=history,
                on_progress=on_progress,
                hook_context=ctx,
                on_tool_call=on_tool_call,
                on_usage=_grab_usage,
                **extra,
            ):
                if piece:
                    parts.append(piece)
                    yield KIND_LLM, piece
        except IdentityRejected:
            logger.exception("引擎拒绝了身份，这不该发生")
            yield KIND_IDENTITY_INVALID, msgs.identity_invalid
            return
        except BaseExceptionGroup as eg:
            _log_exception_group(eg)
            await self._fire_usage_hook(
                captured, ctx, identity=identity, question=content,
                request_id=request_id, started_at=started_at, source=source,
                success=False, error="exception_group",
            )
            # 若已经吐了部分 token，这里再追加一段错误文案；否则就是一整段错误
            yield KIND_ERROR, msgs.error
            return
        except Exception as e:
            logger.exception("流式处理消息时出错")
            await self._fire_usage_hook(
                captured, ctx, identity=identity, question=content,
                request_id=request_id, started_at=started_at, source=source,
                success=False, error=type(e).__name__,
            )
            yield KIND_ERROR, msgs.error
            return

        await self._fire_usage_hook(
            captured, ctx, identity=identity, question=content,
            request_id=request_id, started_at=started_at, source=source,
            success=True,
        )

        reply = "".join(parts)

        # 配置式回复加工 + before_reply hook：和 handle 对齐。
        # 注意这些加工只影响「存进历史」和尾部补充，不改已经吐出去的 token。
        suffix = msgs.reply_suffix
        full = reply + suffix if (suffix and reply) else reply
        full = await self.hooks.before_reply(full, ctx)

        # 后缀/hook 追加的尾巴，补吐给客户端，保证流式看到的和存的一致
        tail = full[len(reply):] if full.startswith(reply) else ""
        if tail:
            yield KIND_LLM, tail

        self._save_turn(session_key, content, full, turn_log)
        logger.info(
            "已流式回复 userid=%s，会话 %s 现有 %d 轮历史",
            raw_userid,
            session_key,
            self.sessions.turn_count(session_key),
        )

        if on_artifacts is not None:
            found = self._turn_artifacts(session_key, turn_started)
            if found:
                await on_artifacts(found)


def _log_exception_group(eg: BaseException) -> None:
    """把 TaskGroup 异常组里的子异常逐个展开打出来，否则根本看不出哪儿错了"""
    logger.error("处理消息时出现异常组: %s", eg)
    for i, exc in enumerate(getattr(eg, "exceptions", ()), 1):
        if isinstance(exc, BaseExceptionGroup):
            logger.error("子异常 #%d 是嵌套的异常组：", i)
            _log_exception_group(exc)
            continue
        logger.error(
            "子异常 #%d: %s: %s",
            i,
            type(exc).__name__,
            exc,
            exc_info=exc,
        )


# --------------------------------------------------------------------------
# 组装
# --------------------------------------------------------------------------


def build_pipeline(config: BotConfig) -> tuple[MessagePipeline, BotEngine]:
    """按配置组装出 pipeline。engine 一并返回，方便调用方收尾时关闭它"""
    hooks = load_hooks(config.hooks_file, env_values=config.env_values)
    mcp = McpToolClient(config.mcp.servers, local_tools=build_local_tools(config))
    backend = create_backend(config.llm)
    engine = BotEngine(config, mcp, backend, hooks=hooks)
    sessions = SessionStore.from_config(config.session, bot_dir=config.bot_dir)
    usage_store = UsageStore.from_config(config.bot_dir)
    return MessagePipeline(config, engine, sessions, hooks, usage_store), engine


async def _start_chat_api(
    config: BotConfig, pipeline: MessagePipeline, port: int | None = None
) -> Any:
    """
    在当前事件循环里起 chat HTTP 服务，返回 AppRunner 供收尾时清理。

    port 为 None 时用 config.api.port；传了就用传入的端口（不改 config 本身）。
    用于同一份 bot 配置在不同端口起多份实例（多进程负载均衡）。
    """
    from aiohttp import web

    from botkit.api_server import create_api_app

    listen_port = config.api.port if port is None else port
    app = create_api_app(config, pipeline, hooks=pipeline.hooks)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=listen_port)
    await site.start()
    logger.info(
        "chat 接口已启动：POST http://0.0.0.0:%d/chat（鉴权：%s）",
        listen_port,
        "Bearer token" if config.api.token else "配置错误：缺少 token",
    )
    return runner


def build_gateway_from_dir(
    bots_dir: str | Path, *, load_env: bool = True
) -> tuple[Any, list[BotEngine]]:
    """
    扫描 bots/ 目录，为每个开了对外接口的 Agent 建独立 pipeline，组装成一个
    多 Agent 网关父 app。返回 (gateway_app, engines)。

    engines 是所有成功挂载的 Agent 的引擎列表，调用方收尾时逐个 aclose。
    单个 Agent 建 pipeline 失败不中断，标为不可用（GET /agents 里报告）。
    """
    from botkit.api_server import GatewayAgent, build_gateway_app

    discovered: list[DiscoveredBot] = discover_api_bots(bots_dir, load_env=load_env)

    agents: list[GatewayAgent] = []
    engines: list[BotEngine] = []
    for d in discovered:
        if d.config is None:
            agents.append(GatewayAgent(name=d.name, error=d.error))
            continue
        try:
            pipeline, engine = build_pipeline(d.config)
        except Exception as e:
            logger.exception("为 Agent %s 组装 pipeline 失败", d.name)
            agents.append(
                GatewayAgent(
                    name=d.name,
                    config=d.config,
                    error=f"组装失败（{type(e).__name__}）：{e}",
                )
            )
            continue
        agents.append(GatewayAgent(name=d.name, config=d.config, pipeline=pipeline))
        engines.append(engine)

    app = build_gateway_app(agents)
    return app, engines


def serve_chat_api(config: BotConfig, port: int | None = None) -> None:
    """
    只起 chat HTTP 接口，不连企微。用于纯 API 部署（对接 Dify/门户）。

    port 为 None 时用 config.api.port；传了就覆盖监听端口（不改 config）。
    让同一份 bot 配置能在不同端口起多份实例，供 Nginx 等做多进程负载均衡。
    """
    setup_logging(config.name, config.log_level)
    pipeline, engine = build_pipeline(config)

    logger.info("正在启动 chat 接口服务 %s（不连企微）", config.name)
    logger.info("提示词来源  : %s", config.prompt_source)
    logger.info("LLM 后端    : %s（%s / %s）", config.llm.client, config.llm.api_url, config.llm.model)
    logger.info("会话隔离    : %s（保留 %d 轮，%d 秒过期）",
                config.session.scope, config.session.max_turns, config.session.ttl_seconds)

    async def main() -> None:
        runner = await _start_chat_api(config, pipeline, port=port)
        try:
            await asyncio.Event().wait()  # 挂住直到取消
        finally:
            await runner.cleanup()

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("收到中断信号，正在退出")
    finally:
        try:
            asyncio.run(engine.aclose())
        except Exception:
            logger.debug("关闭 LLM 后端时出错（忽略）", exc_info=True)
        logger.info("chat 接口服务 %s 已停止", config.name)


def serve_api_gateway(bots_dir: str | Path, port: int = 9000) -> None:
    """
    多 Agent 网关：一个进程、一个端口挂 bots/ 目录下所有开了对外接口的 Agent。

    路由命名空间 /{agent}/chat、/{agent}/health，外加网关级 GET /agents、
    GET /health。每个 Agent 独立 pipeline/engine/SessionStore，按各自 api.token
    鉴权；某个 Agent 配置坏了只标为不可用，不拖垮整个网关。

    改某个 Agent 的 bot.yaml 需重启整个网关才生效（提示词/技能文件仍是热加载）。
    """
    setup_logging("gateway", "INFO")

    app, engines = build_gateway_from_dir(bots_dir)

    # 从 app 里把 Agent 清单捞出来打日志（build_gateway_app 存进了 AGENTS）
    from botkit.api_server import AGENTS

    agents = app[AGENTS]
    available = [a.name for a in agents if a.ok]
    broken = [(a.name, a.error) for a in agents if not a.ok]

    logger.info("正在启动多 Agent 网关：%s", bots_dir)
    logger.info("可用 Agent（%d）：%s", len(available), "、".join(available) or "(无)")
    for name, err in broken:
        logger.warning("不可用 Agent：%s —— %s", name, err)

    if not available:
        logger.error("没有任何可用的 Agent（都没开 api.enabled 或都加载失败），网关不启动")
        return

    async def main() -> None:
        from aiohttp import web

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host="0.0.0.0", port=port)
        await site.start()
        logger.info("网关已启动：http://0.0.0.0:%d/{agent}/chat（GET /agents 看清单）", port)
        try:
            await asyncio.Event().wait()  # 挂住直到取消
        finally:
            await runner.cleanup()

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("收到中断信号，正在退出")
    finally:
        for engine in engines:
            try:
                asyncio.run(engine.aclose())
            except Exception:
                logger.debug("关闭某个 Agent 的 LLM 后端时出错（忽略）", exc_info=True)
        logger.info("多 Agent 网关已停止")


def wecom_message_handlers(
    config: BotConfig,
    pipeline: MessagePipeline,
    *,
    reply_stream: Callable[..., Awaitable[Any]],
    new_stream_id: Callable[[], str],
    download: Any = None,
) -> dict[str, Callable[[dict[str, Any]], Awaitable[None]]]:
    """
    企微各类消息的处理函数：{SDK 事件名: 处理函数}。

    - message.text  文字，进模型。带引用（quote）时，引用的图片、文件、文字一并处理
    - message.file  文件，下载存进会话目录，回一句「已收到」，不进模型
    - message.image / message.mixed  图片、图文混排，连同文字交给模型（要开 llm.vision）

    同一个会话的消息按到达顺序一条一条处理（用户发完文件紧接着问问题时，文件先存完）。
    reply_stream / new_stream_id 由 SDK 提供；download 只在测试里替换。
    """
    from botkit import wecom_media

    download_fn = download or wecom_media.download_media
    locks = wecom_media.KeyedLocks()

    def with_links(reply: Reply) -> str:
        text = reply.text
        # 本轮有产出物时，回复末尾带上下载链接。链接要 api 启用（下载路由才存在）
        # 且配了 api.public_base_url（企微里用户点的是公网/内网可达的地址）才会有。
        if reply.artifacts and config.api.enabled and config.api.public_base_url:
            try:
                items = artifact_links.with_links(
                    config, reply.artifacts, config.api.public_base_url
                )
                text += artifact_links.links_text(items, config.local_tools.retention_days)
            except Exception:
                logger.exception("生成产出物下载链接失败，回复里不带链接")
        return text

    def ordered(
        work: Callable[[dict[str, Any], Callable[[str], Awaitable[None]]], Awaitable[Any]],
    ) -> Callable[[dict[str, Any]], Awaitable[None]]:
        async def handler(frame: dict[str, Any]) -> None:
            stream_id = new_stream_id()

            async def on_progress(label: str) -> None:
                # 中间进度用 finish=False 刷新同一条流式消息。
                # 推送失败不该影响主流程，用户最多是看不到进度提示。
                try:
                    await reply_stream(frame, stream_id, label, False)
                except Exception as e:
                    logger.debug("推送进度失败（忽略）：%s", e)

            async with locks.hold(pipeline.sessions.key_for(frame)):
                try:
                    result = await work(frame, on_progress)
                except Exception:
                    logger.exception("处理企微消息时出错")
                    result = config.messages.error
            text = result if isinstance(result, str) else with_links(result)
            try:
                await reply_stream(frame, stream_id, text, True)
            except Exception:
                logger.exception("发送回复失败，本轮回复丢失")

        return handler

    async def text_work(frame, on_progress):
        # 带引用的文字消息：引用的图片、文件、文字要一起处理。没有引用的走原来的路径，行为不变
        if isinstance((frame.get("body") or {}).get("quote"), dict):
            return await wecom_media.handle_image_message(
                pipeline, frame, download_fn, on_progress=on_progress
            )
        return await pipeline.handle(frame, on_progress=on_progress, source="wecom")

    async def file_work(frame, on_progress):
        await on_progress("正在接收文件...")
        return await wecom_media.handle_file(pipeline, frame, download_fn)

    async def image_work(frame, on_progress):
        return await wecom_media.handle_image_message(
            pipeline, frame, download_fn, on_progress=on_progress
        )

    return {
        "message.text": ordered(text_work),
        "message.file": ordered(file_work),
        "message.image": ordered(image_work),
        "message.mixed": ordered(image_work),
    }


def run_bot(config: BotConfig) -> None:
    """
    启动Agent，阻塞直到进程被中断。

    根据配置决定跑什么：
    - 配了企微凭证 → 连企微长连接；
    - api.enabled → 同时起 chat HTTP 接口；
    - 只开了 chat（没企微）→ 转交 serve_chat_api。
    """
    if not config.has_wecom:
        # 没企微凭证：只可能是纯 chat 部署
        if config.api.enabled:
            serve_chat_api(config)
            return
        # config 校验已保证「至少一样」，这里理论到不了
        raise RuntimeError("既没有企微凭证也没开 chat 接口，无法启动")

    from aibot import WSClient, WSClientOptions, generate_req_id

    setup_logging(config.name, config.log_level)

    pipeline, engine = build_pipeline(config)

    logger.info("正在启动Agent %s", config.name)
    logger.info("提示词来源  : %s", config.prompt_source)
    logger.info("LLM 后端    : %s（%s / %s）", config.llm.client, config.llm.api_url, config.llm.model)
    for server in config.mcp.servers:
        allow = "、".join(server.allow_tools) if server.allow_tools else "(全部)"
        logger.info("MCP 服务端  : %s %s 工具=%s", server.name, server.url, allow)
    logger.info("会话隔离    : %s（保留 %d 轮，%d 秒过期）",
                config.session.scope, config.session.max_turns, config.session.ttl_seconds)
    logger.info("已加载 hook : %s", "、".join(pipeline.hooks.implemented) or "(无)")

    ws_client = WSClient(
        WSClientOptions(bot_id=config.wecom.bot_id, secret=config.wecom.bot_secret)
    )

    # -- 连接类事件 ----------------------------------------------------

    def on_connected() -> None:
        logger.info("WebSocket 已连接")

    def on_authenticated() -> None:
        logger.info("认证成功，Agent %s 已上线", config.name)

    def on_disconnected(reason: Any) -> None:
        logger.warning("连接断开：%s", reason)

    def on_error(err: Any) -> None:
        logger.error("SDK 错误：%s", err)

    # -- 消息 ----------------------------------------------------------

    message_handlers = wecom_message_handlers(
        config,
        pipeline,
        reply_stream=ws_client.reply_stream,
        new_stream_id=lambda: generate_req_id("stream"),
    )

    async def on_enter_chat(frame: dict[str, Any]) -> None:
        try:
            await ws_client.reply_welcome(
                frame,
                {"msgtype": "text", "text": {"content": config.messages.welcome}},
            )
        except Exception:
            logger.exception("发送欢迎语失败")

    # 程序化注册，不用装饰器 —— 这样 WSClient 是函数内的局部对象，
    # 一个进程里理论上可以跑多个 bot，也方便测试
    ws_client.on("connected", on_connected)
    ws_client.on("authenticated", on_authenticated)
    ws_client.on("disconnected", on_disconnected)
    ws_client.on("error", on_error)
    for event, handler in message_handlers.items():
        ws_client.on(event, handler)
    ws_client.on("event.enter_chat", on_enter_chat)

    if config.api.enabled:
        # 企微 + chat 并存：自己管 event loop，把企微连接和 aiohttp 一起挂上。
        async def main() -> None:
            runner = await _start_chat_api(config, pipeline)
            try:
                await ws_client.connect()   # 非阻塞，连上即返回
                await asyncio.Event().wait()  # 挂住直到 Ctrl+C
            finally:
                await runner.cleanup()

        try:
            asyncio.run(main())
        except KeyboardInterrupt:
            logger.info("收到中断信号，正在退出")
        finally:
            try:
                ws_client.disconnect()
            except Exception:
                logger.debug("断开企微连接时出错（忽略）", exc_info=True)
            try:
                asyncio.run(engine.aclose())
            except Exception:
                logger.debug("关闭 LLM 后端时出错（忽略）", exc_info=True)
            logger.info("Agent %s 已停止", config.name)
    else:
        # 只连企微：沿用 SDK 自带的阻塞式 run（内部管 loop）
        try:
            ws_client.run()
        except KeyboardInterrupt:
            logger.info("收到中断信号，正在退出")
        finally:
            try:
                asyncio.run(engine.aclose())
            except Exception:
                logger.debug("关闭 LLM 后端时出错（忽略）", exc_info=True)
            logger.info("Agent %s 已停止", config.name)
