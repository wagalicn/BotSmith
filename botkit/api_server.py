"""
对外 chat HTTP 接口（/chat）

把Agent包成一个 HTTP 端点，供 Dify、自研门户或任何第三方调用。
和企微长连接共用同一套对话逻辑（build_pipeline），只是入口从企微消息帧
换成了 HTTP 请求。

契约：
    POST /chat
      Header: Authorization: Bearer <token>   （API 启用时必填）
      Body:   {"message": "...", "user": "L220104", "session_id": "可选"}
      Resp:   {"reply": "...", "kind": "llm", "session_id": "..."}

    GET /health -> {"ok": true, "bot": "<name>"}   （探活，免鉴权）

    GET /.well-known/agent-card.json -> Agent 名片（自我介绍，见 botkit/agent_card.py）
      Header: Authorization: Bearer <token>   （和 /chat 一样要鉴权）

自定义端点：bot 可以在自己的 hooks.py 里实现 register_routes(app, config,
pipeline)，往这个 app 上挂它特有的路由（比如某个 bot 的结构化分析端点）。
框架在应用级中间件统一执行 Bearer 鉴权和请求体大小限制；业务 handler
仍负责校验自己的字段和权限。

设计要点：
- user / session_id 由调用方（门户/Dify）提供，本服务不发号、不做账号体系。
- 同一 (user, session_id) 的连续请求 = 连续多轮对话，上下文由 SessionStore 维持。
- 不传 session_id 时退化成「按 user 隔离」（每个用户一条上下文）。
- 绑 0.0.0.0：必须经受控网络或 TLS 反向代理暴露；框架负责 Bearer 鉴权，
  MCP 服务端仍需做最终身份授权。配置页面继续只绑本机。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from aiohttp import web

from botkit import artifact_links
from botkit.agent_card import CARD_PATH, build_agent_card
from botkit.artifact_links import ARTIFACT_ROUTE, ARTIFACT_ROUTE_NAME
from botkit.config import (
    BotConfig,
    get_message_lang,
    reset_message_lang,
    set_message_lang,
)
from botkit.hooks import Hooks
from botkit.runtime import MessagePipeline

logger = logging.getLogger("botkit.api")

# 明确限制所有 Agent API（包括 register_routes 自定义端点）的请求体。
# 字段上限还会在 /chat 解析后单独检查，避免超长身份、会话 key 和 prompt。
MAX_REQUEST_BYTES = 1024 * 1024
MAX_MESSAGE_CHARS = 100_000
MAX_USER_CHARS = 256
MAX_SESSION_ID_CHARS = 256
HEALTH_ROUTE_NAME = "botkit-health"


def _m(zh: str, en: str) -> str:
    """按当前语言选中/英消息。默认中文。"""
    return en if get_message_lang() == "en" else zh


def _lang_from_header(accept_language: str) -> str:
    """从 Accept-Language 头粗略判断中/英。默认中文。"""
    first = (accept_language or "").lower().split(",")[0].strip()
    return "en" if first.startswith("en") else "zh"

PIPELINE = web.AppKey("pipeline", MessagePipeline)
CONFIG = web.AppKey("config", BotConfig)


def check_auth(request: web.Request, cfg: BotConfig) -> web.Response | None:
    """
    校验 Authorization: Bearer <token>。

    正常配置加载会保证 API 启用时 token 非空；空 token 分支仅保留给直接
    构造配置的测试和向后兼容调用。所有 Agent 子应用路由由安全中间件统一调用。
    """
    token = cfg.api.token
    if not token:
        return None
    auth = request.headers.get("Authorization", "")
    expected = f"Bearer {token}"
    if not hmac.compare_digest(auth.encode("utf-8"), expected.encode("utf-8")):
        return web.json_response(
            {"error": _m(
                "未授权：请在请求头带 Authorization: Bearer <token>",
                "Unauthorized: send Authorization: Bearer <token> in the header",
            )},
            status=401,
        )
    return None


@web.middleware
async def api_security_middleware(
    request: web.Request, handler: Any
) -> web.StreamResponse:
    """
    对内置和 register_routes 自定义端点统一执行鉴权。

    只有框架命名的 liveness 路由免鉴权。语言上下文也在这里设置，确保在
    handler 之前返回的 401 能遵循 Accept-Language。
    """
    language_token = set_message_lang(
        _lang_from_header(request.headers.get("Accept-Language", ""))
    )
    try:
        route_name = getattr(request.match_info.route, "name", None)
        # 产出物下载链接自带签名（含到期时间），签名就是凭证，所以不再要 Bearer token；
        # 签名在 handler 里校验，校验不过一律拒绝。
        if route_name not in (HEALTH_ROUTE_NAME, ARTIFACT_ROUTE_NAME):
            cfg: BotConfig = request.app[CONFIG]
            unauthorized = check_auth(request, cfg)
            if unauthorized is not None:
                return unauthorized
        return await handler(request)
    finally:
        reset_message_lang(language_token)


def _text_field(
    payload: dict[str, Any], name: str, max_chars: int
) -> tuple[str, web.Response | None]:
    """读取并限制 /chat 字符串字段；不把对象或数字静默转成字符串。"""
    raw = payload.get(name)
    if raw is None:
        return "", None
    if not isinstance(raw, str):
        return "", web.json_response(
            {"error": _m(
                f"{name} 应该是字符串",
                f"{name} must be a string",
            )},
            status=400,
        )
    value = raw.strip()
    if len(value) > max_chars:
        return "", web.json_response(
            {"error": _m(
                f"{name} 过长，最多允许 {max_chars} 个字符",
                f"{name} is too long; the limit is {max_chars} characters",
            )},
            status=413,
        )
    return value, None


def _frame_from_request(message: str, user: str, session_id: str) -> dict[str, Any]:
    """
    把 HTTP 请求拼成一个企微消息帧的形状，好复用 pipeline.handle。

    session_id 放进 chatid + chattype=group，让 SessionStore 按它隔离上下文：
    同一 (user, session_id) 续接，换 session_id 换会话。
    不传 session_id 就当单聊，按 user 隔离。
    """
    body: dict[str, Any] = {
        "from": {"userid": user},
        "text": {"content": message},
    }
    if session_id:
        body["chattype"] = "group"
        body["chatid"] = f"api:{session_id}"
    else:
        body["chattype"] = "single"
    return {"body": body}


async def _handle_chat(request: web.Request) -> web.Response:
    # 对外接口按调用方的 Accept-Language 返回中/英错误；默认中文。
    # 用 try/finally 恢复，避免污染后续请求。
    token = set_message_lang(_lang_from_header(request.headers.get("Accept-Language", "")))
    try:
        try:
            payload = await request.json()
        except web.HTTPRequestEntityTooLarge:
            raise
        except Exception:
            return web.json_response(
                {"error": _m("请求体不是合法 JSON", "The request body is not valid JSON")},
                status=400,
            )
        if not isinstance(payload, dict):
            return web.json_response(
                {"error": _m("请求体应该是一个 JSON 对象", "The request body should be a JSON object")},
                status=400,
            )

        message, error = _text_field(payload, "message", MAX_MESSAGE_CHARS)
        if error is not None:
            return error
        user, error = _text_field(payload, "user", MAX_USER_CHARS)
        if error is not None:
            return error
        session_id, error = _text_field(
            payload, "session_id", MAX_SESSION_ID_CHARS
        )
        if error is not None:
            return error

        if not message:
            return web.json_response(
                {"error": _m("缺少 message", "Missing message")}, status=400
            )
        if not user:
            return web.json_response(
                {"error": _m(
                    "缺少 user（调用方要提供用户标识）",
                    "Missing user (the caller must provide a user identifier)",
                )},
                status=400,
            )

        pipeline: MessagePipeline = request.app[PIPELINE]
        frame = _frame_from_request(message, user, session_id)

        # 流式：调用方带 Accept: text/event-stream 时走 SSE 逐段推送
        if _wants_sse(request):
            return await _stream_chat(request, pipeline, frame, session_id)

        try:
            reply = await pipeline.handle(frame, source="api")
        except Exception:
            logger.exception("处理 /chat 请求时出错 user=%s", user)
            return web.json_response(
                {"error": _m("服务端处理出错，请查看日志", "Server error while processing, check the logs")},
                status=500,
            )

        result: dict[str, Any] = {
            "reply": reply.text,
            "kind": reply.kind,
            "session_id": session_id,
        }
        if reply.artifacts:
            result["artifacts"] = _artifact_items(request, reply.artifacts, "/chat")
        return web.json_response(result)
    finally:
        reset_message_lang(token)


def _request_base(request: web.Request, route: str) -> str:
    """由本次请求推出这个 Agent 的根地址（含网关前缀）。route 是本请求命中的路由，如 /chat。"""
    path = request.rel_url.raw_path
    prefix = path[: -len(route)] if path.endswith(route) else ""
    return f"{request.scheme}://{request.host}{prefix}"


def _artifact_items(
    request: web.Request, artifacts: list[dict[str, Any]], route: str
) -> list[dict[str, Any]]:
    """本轮产出物 -> 对外返回的条目（带签名下载链接）。"""
    cfg: BotConfig = request.app[CONFIG]
    base = cfg.api.public_base_url or _request_base(request, route)
    return artifact_links.with_links(cfg, artifacts, base)


def _content_disposition(name: str) -> str:
    """附件头：ASCII 兜底名 + RFC 5987 的 UTF-8 名，中文文件名在各浏览器都能正常保存。"""
    fallback = (
        name.encode("ascii", "replace").decode("ascii")
        .replace('"', "").replace("\\", "").replace("?", "_")
    )
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


async def _handle_artifact_download(request: web.Request) -> web.StreamResponse:
    """
    GET /artifacts/{dir}/{path}?exp=&sig=：下载一个产出物。

    凭证是链接里的签名，不是 Bearer token。校验顺序：签名 -> 有效期 -> 文件。
    文件这一步任何原因（不存在、不在沙箱内、没登记、过期被清理）都回 404，不区分，
    不给探测文件是否存在的机会。
    """
    cfg: BotConfig = request.app[CONFIG]
    pipeline: MessagePipeline = request.app[PIPELINE]
    dir_id = request.match_info["dir_id"]
    rel = request.match_info["path"]

    status = artifact_links.verify(
        cfg.api.token,
        dir_id,
        rel,
        request.query.get("exp", ""),
        request.query.get("sig", ""),
    )
    if status == artifact_links.BAD:
        return web.json_response(
            {"error": _m("下载链接无效", "Invalid download link")}, status=403
        )
    if status == artifact_links.EXPIRED:
        return web.json_response(
            {"error": _m("下载链接已过期", "The download link has expired")}, status=410
        )

    toolbox = getattr(getattr(pipeline.engine, "mcp", None), "local_toolbox", None)
    target = toolbox.resolve_download(dir_id, rel) if toolbox else None
    not_found = web.json_response(
        {"error": _m("文件不存在或已被清理", "The file does not exist or has been cleaned up")},
        status=404,
    )
    if target is None:
        return not_found
    try:
        data = await asyncio.to_thread(target.read_bytes)
    except OSError:
        return not_found

    return web.Response(
        body=data,
        headers={
            # 一律当二进制附件下载，浏览器不会在 API 域名下直接渲染 HTML（防止里面的脚本运行）
            "Content-Type": "application/octet-stream",
            "Content-Disposition": _content_disposition(target.name),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            # URL 里带签名，别让它出现在 Referer 或被缓存
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "private, no-store",
        },
    )


def _wants_sse(request: web.Request) -> bool:
    """调用方是否要 SSE 流式（Accept 里带 text/event-stream）"""
    return "text/event-stream" in request.headers.get("Accept", "")


def _sse_event(data: dict[str, Any], event: str | None = None) -> bytes:
    """拼一条 SSE 帧。data 用 JSON 编码，避免 token 里的换行破坏协议。"""
    prefix = f"event: {event}\n" if event else ""
    return (prefix + f"data: {json.dumps(data, ensure_ascii=False)}\n\n").encode("utf-8")


async def _stream_chat(
    request: web.Request,
    pipeline: MessagePipeline,
    frame: dict[str, Any],
    session_id: str,
) -> web.StreamResponse:
    """
    用 SSE 把回复逐段推给调用方。事件约定：
    - 文本增量：`data: {"delta": "..."}`
    - 进度提示：`event: progress` + `data: {"text": "..."}`
    - 结束：    `event: done` + `data: {"kind": "...", "session_id": "..."}`

    一旦开始 streaming，HTTP 状态码已是 200，中途出错只能用 error 事件告知，
    没法再改状态码——这是 SSE 的固有特性。
    """
    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # 关掉 Nginx 缓冲，token 才能实时到
        },
    )
    await resp.prepare(request)

    async def on_progress(label: str) -> None:
        try:
            await resp.write(_sse_event({"text": label}, event="progress"))
        except Exception:
            logger.debug("推送 SSE 进度失败（忽略）", exc_info=True)

    found: list[dict[str, Any]] = []

    async def on_artifacts(items: list[dict[str, Any]]) -> None:
        found.extend(items)

    last_kind = "llm"
    try:
        async for kind, piece in pipeline.handle_stream(
            frame, on_progress=on_progress, source="api", on_artifacts=on_artifacts
        ):
            last_kind = kind
            await resp.write(_sse_event({"delta": piece}))
    except Exception:
        logger.exception("SSE 流式处理出错")
        await resp.write(_sse_event({"message": "服务端处理出错"}, event="error"))
        await resp.write_eof()
        return resp

    done: dict[str, Any] = {"kind": last_kind, "session_id": session_id}
    if found:
        done["artifacts"] = _artifact_items(request, found, "/chat")
    await resp.write(_sse_event(done, event="done"))
    await resp.write_eof()
    return resp


async def _handle_health(request: web.Request) -> web.Response:
    cfg: BotConfig = request.app[CONFIG]
    return web.json_response({"ok": True, "bot": cfg.name})


def _dumps_utf8(data: Any) -> str:
    """名片里有中文，直接输出 UTF-8 而不是 \\uXXXX 转义，curl 看着省事。"""
    return json.dumps(data, ensure_ascii=False)


def _card_base_url(request: web.Request) -> str:
    """
    这个 Agent 对外的根地址，由收到的请求推出：协议和主机取自本次请求，
    再加上网关的挂载前缀（单 Agent 时没有前缀）。

    经反向代理对外时，这里拿到的协议和主机可能不是调用方看到的那个。
    """
    path = request.rel_url.raw_path
    prefix = path[: -len(CARD_PATH)] if path.endswith(CARD_PATH) else ""
    return f"{request.scheme}://{request.host}{prefix}"


async def _handle_agent_card(request: web.Request) -> web.Response:
    """GET /.well-known/agent-card.json：本 Agent 的名片，鉴权规则和其他路由一致。"""
    cfg: BotConfig = request.app[CONFIG]
    return web.json_response(
        build_agent_card(cfg, _card_base_url(request)), dumps=_dumps_utf8
    )


def create_api_app(
    config: BotConfig,
    pipeline: MessagePipeline,
    hooks: Hooks | None = None,
    base_path: str = "",
) -> web.Application:
    """
    组装 chat API 的 aiohttp app。pipeline 由调用方建好传入（和企微复用同一个）。

    传入 hooks 且 bot 实现了 register_routes 时，会让 bot 往这个 app 上挂它
    自己的自定义路由（骨架不感知具体是什么端点）。

    base_path 是自定义路由的前缀（默认 ""）：单 Agent 模式传空（裸路径，
    现状不变）；将来多 Agent 网关模式传 "/{agent}"，透传给 bot 的
    register_routes。注意 /chat、/health 和名片端点是框架内置端点，仍挂在
    裸路径上；base_path 只影响 bot 通过 register_routes 挂的自定义路由。
    """
    if not config.api.token:
        raise ValueError("创建 Agent API 时必须配置非空的 api.token")

    app = web.Application(
        middlewares=[api_security_middleware],
        client_max_size=MAX_REQUEST_BYTES,
    )
    app[CONFIG] = config
    app[PIPELINE] = pipeline
    app.router.add_post("/chat", _handle_chat)
    app.router.add_get("/health", _handle_health, name=HEALTH_ROUTE_NAME)
    app.router.add_get(CARD_PATH, _handle_agent_card)
    app.router.add_get(
        ARTIFACT_ROUTE + "/{dir_id}/{path:.+}",
        _handle_artifact_download,
        name=ARTIFACT_ROUTE_NAME,
    )

    if hooks is not None and hooks.has_routes:
        logger.info("加载 bot 自定义路由（register_routes），前缀=%r", base_path)
        hooks.register_routes(app, config, pipeline, base_path=base_path)

    return app


# --------------------------------------------------------------------------
# 多 Agent 网关：一个进程、一个端口挂多个 Agent
#
# 命名空间 /{agent}/...：每个 Agent 用 create_api_app 建一个子 app（裸路径
# /chat、/health、以及它自己 register_routes 挂的端点），再用 aiohttp 的
# add_subapp 统一加 /{agent} 前缀。对外表现为 /{agent}/chat 等。
#
# 关键：子 app 用 base_path=""（裸路径），前缀完全交给 add_subapp，避免和
# base_path 机制叠加导致前缀重复。每个子 app 自带独立的 CONFIG/PIPELINE，
# _handle_chat 取到的就是对应 Agent 的 config/pipeline —— per-Agent 的
# pipeline/engine/SessionStore 隔离与按各自 api.token 鉴权，天然成立。
# --------------------------------------------------------------------------


@dataclass
class GatewayAgent:
    """
    网关里的一个 Agent 条目。

    pipeline 非 None 表示可挂载；为 None（通常连带 error）表示配置加载失败，
    不挂它的路由，但仍在 GET /agents 里标为不可用。
    """

    name: str
    config: BotConfig | None = None
    pipeline: MessagePipeline | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.pipeline is not None and self.config is not None


AGENTS = web.AppKey("agents", list)


async def _handle_agents(request: web.Request) -> web.Response:
    """
    GET /agents：列出网关里所有 Agent 及在线状态（名字、是否可用、错误原因）。

    免鉴权——这是给门户列出有哪些 Agent 用的发现接口，不涉及对话内容或密钥。
    所以这里只有名字、状态和路径，**不含**简介和技能说明：这些在名片里，
    要带该 Agent 的 token 去取 /{agent}/.well-known/agent-card.json。
    """
    agents: list[GatewayAgent] = request.app[AGENTS]
    return web.json_response(
        {
            "agents": [
                {
                    "name": a.name,
                    "ok": a.ok,
                    "path": f"/{a.name}/chat",
                    "error": a.error,
                }
                for a in agents
            ]
        }
    )


async def _handle_gateway_health(request: web.Request) -> web.Response:
    """网关整体探活，免鉴权。available 是能对话的 Agent 数。"""
    agents: list[GatewayAgent] = request.app[AGENTS]
    return web.json_response(
        {
            "ok": True,
            "agents": len(agents),
            "available": sum(1 for a in agents if a.ok),
        }
    )


def build_gateway_app(agents: list[GatewayAgent]) -> web.Application:
    """
    组装多 Agent 网关的父 app（纯函数，不起端口，方便用 TestClient 测）。

    - 每个可用 Agent（pipeline 非 None）用 create_api_app 建子 app（base_path=""，
      裸路径），add_subapp(f"/{name}") 挂到 /{name} 命名空间下；
    - 不可用的 Agent 不挂路由，只在 GET /agents 里报告；
    - 父 app 提供 GET /agents 和 GET /health（都免鉴权）。
    """
    app = web.Application()
    app[AGENTS] = agents
    app.router.add_get("/agents", _handle_agents)
    app.router.add_get("/health", _handle_gateway_health)

    for a in agents:
        if not a.ok:
            logger.warning("Agent %s 不可用，不挂载：%s", a.name, a.error)
            continue
        assert a.config is not None and a.pipeline is not None  # ok 已保证
        hooks = getattr(a.pipeline, "hooks", None)
        sub = create_api_app(a.config, a.pipeline, hooks=hooks, base_path="")
        app.add_subapp(f"/{a.name}", sub)
        logger.info("网关已挂载 Agent：/%s/chat", a.name)

    return app
