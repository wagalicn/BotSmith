"""
配置页面的 HTTP 层

aiohttp（本来就是依赖）+ 一个静态单页，没有构建步骤 ——
同事拿到目录就能跑，不需要装 Node。

安全上的取舍：只监听 127.0.0.1，不做登录。这个页面能读写真实密钥、
能改磁盘上的文件，所以它被设计成"本机小工具"而不是"内部网站"。
不要改成 0.0.0.0。
"""

from __future__ import annotations

import hmac
import logging
import secrets
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import web

from botkit.config import get_message_lang, reset_message_lang, set_message_lang
from botkit.ui import service
from botkit.ui.service import UiError

logger = logging.getLogger("botkit.ui")


def _m(zh: str, en: str) -> str:
    """按当前语言选中/英消息（和 config/service 共用同一个 contextvar）。"""
    return en if get_message_lang() == "en" else zh


def _lang_from_header(accept_language: str) -> str:
    """从 Accept-Language 头粗略判断中/英。默认中文（和后端默认一致）。"""
    al = (accept_language or "").lower()
    # 浏览器切成英文时头形如 "en-US,en;q=0.9"；只要排在中文前面就按英文
    first = al.split(",")[0].strip()
    if first.startswith("en"):
        return "en"
    return "zh"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8771

STATIC_DIR = Path(__file__).parent / "static"

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

# 项目根目录（bots/ 的父目录）。用 AppKey 而不是裸字符串，aiohttp 推荐这么写
PROJECT_ROOT = web.AppKey("project_root", Path)

# 会话 token：每次启动随机生成、只放内存，注入到 index.html 的 <meta>，
# 前端所有 /api 请求用这个头带回来。外部网页受同源策略限制读不到首页，拿不到它。
UI_TOKEN = web.AppKey("ui_token", str)
TOKEN_HEADER = "X-Botkit-Token"
# 预览上传路由名：守卫中间件只对它放行 multipart/form-data
UPLOAD_ROUTE_NAME = "botkit-preview-upload"
TOKEN_PLACEHOLDER = "__BOTKIT_TOKEN__"

LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _root(request: web.Request) -> Path:
    return request.app[PROJECT_ROOT]


def _fail(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


@web.middleware
async def lang_middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
    """
    按请求的 Accept-Language 设置后端报错/摘要的语言，请求结束后恢复。

    放在最外层：这样 error_middleware 的兜底消息、以及各 handler 调到的
    service / config 层报错都能按浏览器选的语言输出。CLI / 运行时不经过这里，
    默认永远中文。
    """
    lang = _lang_from_header(request.headers.get("Accept-Language", ""))
    token = set_message_lang(lang)
    try:
        return await handler(request)
    finally:
        reset_message_lang(token)


@web.middleware
async def error_middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
    """
    把异常统一转成 JSON。UiError 的消息是写给用户看的，直接透出；
    其他异常记完整堆栈，只给用户一句概要。
    """
    try:
        return await handler(request)
    except UiError as e:
        return _fail(str(e))
    except web.HTTPException:
        raise
    except Exception as e:
        logger.exception("处理 %s %s 时出错", request.method, request.path)
        return _fail(_m(
            f"服务端出错（{type(e).__name__}）：{e}",
            f"Server error ({type(e).__name__}): {e}",
        ), status=500)


@web.middleware
async def local_only_middleware(
    request: web.Request, handler: Handler
) -> web.StreamResponse:
    """
    只放行本机请求。即使有人把监听地址改成 0.0.0.0，也还有这一道。
    这个页面能改配置和读密钥，不该被别的机器访问。
    """
    peer = request.remote or ""
    if peer not in ("127.0.0.1", "::1", "localhost"):
        logger.warning("拒绝了来自 %s 的请求（配置页面只允许本机访问）", peer)
        return _fail(_m(
            "配置页面只允许本机访问",
            "The config page is accessible from the local machine only",
        ), status=403)
    return await handler(request)


def _hostname(host_header: str) -> str:
    """从 Host 头里取主机名（去掉端口），兼容 [::1]:8771 这种 IPv6 写法。"""
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return h[1:end] if end > 0 else ""
    if h.count(":") == 1:
        return h.rsplit(":", 1)[0]
    return h


@web.middleware
async def request_guard_middleware(
    request: web.Request, handler: Handler
) -> web.StreamResponse:
    """
    挡住「本机浏览器里的恶意网页」—— local_only_middleware 只看来源 IP，
    而本机浏览器发出的请求 IP 天然是 127.0.0.1，那一道拦不住网页。

    1. Host 必须是回环地址：防 DNS rebinding（攻击者域名解析到 127.0.0.1 后读接口返回）
    2. /api/*：Origin 必须同源；没 Origin 时 Sec-Fetch-Site 必须是 same-origin/none
    3. /api/* 带请求体的写操作必须是 application/json：逼跨站请求走 CORS 预检，
       服务端不回 CORS 头，预检必败（以前 text/plain 的简单请求能直接打进来）
    4. /api/* 必须带正确的会话 token
    """
    host = request.headers.get("Host", "")
    if _hostname(host) not in LOOPBACK_HOSTNAMES:
        logger.warning("拒绝了 Host=%r 的请求（配置页只接受 127.0.0.1 / localhost）", host)
        return _fail(_m(
            "请用 127.0.0.1 或 localhost 访问配置页面",
            "Please open the config page via 127.0.0.1 or localhost",
        ), status=403)

    if not request.path.startswith("/api/"):
        return await handler(request)

    origin = request.headers.get("Origin")
    if origin is not None:
        if origin.strip().lower() != f"http://{host.strip().lower()}":
            logger.warning("拒绝了跨站请求 Origin=%r %s %s", origin, request.method, request.path)
            return _fail(_m("跨站请求被拒绝", "Cross-site request rejected"), status=403)
    else:
        site = request.headers.get("Sec-Fetch-Site")
        if site is not None and site not in ("same-origin", "none"):
            logger.warning("拒绝了跨站请求 Sec-Fetch-Site=%r %s %s", site, request.method, request.path)
            return _fail(_m("跨站请求被拒绝", "Cross-site request rejected"), status=403)

    if request.method in _UNSAFE_METHODS and request.body_exists:
        # 只有预览上传这一个路由允许 multipart（要传文件）。它仍然要过上面的 Origin /
        # Sec-Fetch-Site 检查和下面的会话 token 头，跨站网页发不出带自定义头的请求。
        is_upload = (
            getattr(request.match_info.route, "name", None) == UPLOAD_ROUTE_NAME
            and request.content_type == "multipart/form-data"
        )
        if request.content_type != "application/json" and not is_upload:
            return _fail(_m(
                "请求体必须是 application/json",
                "Request body must be application/json",
            ), status=415)

    sent = request.headers.get(TOKEN_HEADER, "")
    expected = request.app[UI_TOKEN]
    if not hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8")):
        return _fail(_m(
            "页面会话已失效（配置页可能重启过），请刷新页面",
            "Page session expired (the config page may have restarted); please reload",
        ), status=401)

    return await handler(request)


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------


async def api_options(request: web.Request) -> web.Response:
    return web.json_response(service.form_options())


async def api_list_bots(request: web.Request) -> web.Response:
    return web.json_response({"bots": service.list_bots(_root(request))})


async def api_read_bot(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    return web.json_response(service.read_bot(_root(request), name))


async def api_create_bot(request: web.Request) -> web.Response:
    payload = await _json_body(request)
    name = str(payload.get("name") or "").strip()
    result = service.create_new_bot(_root(request), name)
    return web.json_response(result, status=201)


async def api_save_bot(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    payload = await _json_body(request)
    return web.json_response(service.save_bot(_root(request), name, payload))


async def api_delete_bot(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    return web.json_response(service.delete_bot(_root(request), name))


async def api_export_bot(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    return web.json_response(service.export_bot(_root(request), name))


async def api_import_bot(request: web.Request) -> web.Response:
    payload = await _json_body(request)
    result = service.import_bot(_root(request), payload)
    return web.json_response(result, status=201)


async def api_list_skills(request: web.Request) -> web.Response:
    return web.json_response({"skills": service.list_skills(_root(request))})


async def api_upload_skill(request: web.Request) -> web.Response:
    payload = await _json_body(request)
    result = service.upload_skill(
        _root(request),
        str(payload.get("name", "")),
        str(payload.get("content", "")),
    )
    return web.json_response(result, status=201)


async def api_delete_skill(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    return web.json_response(service.delete_skill(_root(request), name))


async def api_check_prompt(request: web.Request) -> web.Response:
    payload = await _json_body(request)
    return web.json_response(service.check_prompt(str(payload.get("prompt", ""))))


async def api_usage(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    month = request.query.get("month") or None
    return web.json_response(service.read_usage(_root(request), name, month))


async def api_validate_bot(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    bot_dir = service.bot_dir_for(_root(request), name)
    return web.json_response(service.validate_bot_dir(bot_dir))


async def api_probe_mcp(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    server = request.query.get("server") or None
    result = await service.probe_mcp(_root(request), name, server)
    return web.json_response(result)


async def api_probe_wecom(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    wait = request.query.get("wait") == "1"
    result = await service.probe_wecom(
        _root(request), name, wait_for_message=wait
    )
    return web.json_response(result)


async def api_preview(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    payload = await _json_body(request)
    history = payload.get("history")
    if history is not None and not isinstance(history, list):
        raise UiError("history 应该是消息列表")
    result = await service.preview_chat(
        _root(request),
        name,
        str(payload.get("message", "")),
        history=history,
        identity=(payload.get("identity") or None),
    )
    return web.json_response(result)


async def api_preview_artifact(request: web.Request) -> web.Response:
    """GET：下载预览里产出的文件。token 只在预览期间有效，清空或关闭页面后失效。"""
    from urllib.parse import quote

    name = request.match_info["name"]
    data, filename = service.read_preview_artifact(name, request.match_info["token"])
    fallback = filename.encode("ascii", "replace").decode("ascii").replace('"', "").replace("?", "_")
    return web.Response(
        body=data,
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Disposition": (
                f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"
            ),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


async def api_preview_upload(request: web.Request) -> web.Response:
    """
    POST multipart/form-data：预览里上传文件，字段 files（可多个），可选字段 identity。
    identity 必须排在文件前面（流式读取，读到文件时要已经知道存到哪个会话）。

    边读边限：个数、单文件、合计任何一项超了就不再保存数据；为了让浏览器能收到
    错误说明，会把剩下的内容读掉丢弃，但读到合计上限的两倍就直接断开。
    """
    name = request.match_info["name"]
    if request.content_type != "multipart/form-data":
        raise UiError(_m(
            "上传文件要用 multipart/form-data 提交",
            "Files must be submitted as multipart/form-data",
        ))
    limits = service.preview_upload_limits(_root(request), name)
    max_files = limits["max_files"]
    max_file = limits["max_file_bytes"]
    max_total = limits["max_total_bytes"]

    reader = await request.multipart()
    identity: str | None = None
    files: list[tuple[str, bytes]] = []
    total = 0
    problem: str | None = None

    async for part in reader:
        if part.name == "identity" and not part.filename:
            identity = ((await part.text()).strip()[:256]) or None
            continue
        if part.name != "files" or not part.filename:
            continue
        if problem is None and len(files) >= max_files:
            problem = _m(
                f"一次最多上传 {max_files} 个文件", f"At most {max_files} files per upload"
            )
        buf = bytearray()
        while True:
            chunk = await part.read_chunk(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_total * 2:
                raise UiError(_m(
                    "上传的内容太大，已中止", "The upload is too large and was aborted"
                ))
            if problem is not None:
                continue  # 已经出错：只读掉丢弃，不再累积
            buf += chunk
            if len(buf) > max_file:
                problem = _m(
                    f"{part.filename} 超过单文件上限 {max_file} 字节",
                    f"{part.filename} exceeds the per-file limit of {max_file} bytes",
                )
                buf = bytearray()
        if problem is None:
            files.append((part.filename, bytes(buf)))
            if total > max_total:
                problem = _m(
                    f"这次上传合计超过一次上传的合计上限 {max_total} 字节",
                    f"This upload exceeds the per-upload total limit of {max_total} bytes",
                )

    if problem is not None:
        raise UiError(problem)
    result = await service.preview_upload(_root(request), name, files, identity=identity)
    return web.json_response(result)


async def api_preview_reset(request: web.Request) -> web.Response:
    """POST：清空预览时调用，让这个 Agent 预览里发出去的下载 token 全部失效。"""
    name = request.match_info["name"]
    return web.json_response({"revoked": service.revoke_preview_artifacts(name)})


def _sse_event(data: Any, event: str | None = None) -> bytes:
    """拼一条 SSE 帧，data 用 JSON 编码（避免文本里的换行破坏协议）。"""
    import json

    prefix = f"event: {event}\n" if event else ""
    return (prefix + f"data: {json.dumps(data, ensure_ascii=False)}\n\n").encode("utf-8")


async def api_preview_stream(request: web.Request) -> web.StreamResponse:
    """
    预览对话的 SSE 流式版（打字机）。事件：
      data: {"delta": "..."}                     文本增量
      event: tool  / data: {tool,args,result,...} 一次工具调用
      event: artifacts / data: {artifacts:[{token,name,size,description}]} 本轮产出物
      event: done  / data: {identity_used,history} 收尾
      event: error / data: {message}              进 LLM 后的错误

    开流前的错误（配置没过校验、身份不符）仍以普通 JSON（4xx）返回，
    由 error_middleware 处理——所以这里先取生成器的第一个事件触发前置校验，
    拿到第一个事件后再 prepare 响应、开始写流。
    """
    name = request.match_info["name"]
    payload = await _json_body(request)
    history = payload.get("history")
    if history is not None and not isinstance(history, list):
        raise UiError(_m("history 应该是消息列表", "history should be a message list"))

    agen = service.preview_chat_stream(
        _root(request),
        name,
        str(payload.get("message", "")),
        history=history,
        identity=(payload.get("identity") or None),
    )

    # 先触发前置校验：开流前的 UiError 在这里抛出，交给 error_middleware 转 JSON，
    # 此时还没 prepare，可以正常返回 4xx。
    try:
        first = await agen.__anext__()
    except StopAsyncIteration:
        first = None

    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
    await resp.prepare(request)

    async def write_event(item: tuple[str, Any]) -> None:
        kind, data = item
        if kind == "delta":
            await resp.write(_sse_event({"delta": data}))
        elif kind == "tool":
            await resp.write(_sse_event(data, event="tool"))
        elif kind == "artifacts":
            await resp.write(_sse_event({"artifacts": data}, event="artifacts"))
        elif kind == "error":
            await resp.write(_sse_event({"message": data}, event="error"))
        elif kind == "done":
            await resp.write(_sse_event(data, event="done"))

    try:
        if first is not None:
            await write_event(first)
        async for item in agen:
            await write_event(item)
    except Exception:
        logger.exception("预览 SSE 写流时出错 name=%s", name)
        await resp.write(_sse_event({"message": "服务端处理出错"}, event="error"))

    await resp.write_eof()
    return resp


async def _json_body(request: web.Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception as e:
        raise UiError(_m(
            f"请求体不是合法 JSON：{e}",
            f"The request body is not valid JSON: {e}",
        )) from e
    if not isinstance(payload, dict):
        raise UiError(_m(
            "请求体应该是一个 JSON 对象",
            "The request body should be a JSON object",
        ))
    return payload


# --------------------------------------------------------------------------
# 静态页面
# --------------------------------------------------------------------------


async def index(request: web.Request) -> web.StreamResponse:
    target = STATIC_DIR / "index.html"
    if not target.is_file():
        return web.Response(text="缺少 index.html，安装可能不完整", status=500)
    html = target.read_text(encoding="utf-8").replace(
        TOKEN_PLACEHOLDER, request.app[UI_TOKEN]
    )
    return web.Response(
        text=html,
        content_type="text/html",
        headers={
            "Cache-Control": "no-store",
            # 首页里有会话 token，禁止被别的站点嵌进 iframe（点击劫持）
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer",
        },
    )


async def static_file(request: web.Request) -> web.StreamResponse:
    """
    服务 static/ 下的资源，禁用缓存。

    配置页面是本机小工具、会频繁迭代，浏览器缓存住旧的 app.js / i18n.js
    会让"改了不生效"（典型表现：新按钮点了没反应）。所以这里统一 no-store，
    不走 add_static 的默认缓存策略。
    """
    name = request.match_info["name"]
    target = (STATIC_DIR / name).resolve()
    # 防目录穿越：解析后必须仍在 STATIC_DIR 内
    base = STATIC_DIR.resolve()
    if not target.is_relative_to(base) or not target.is_file():
        return web.Response(text="not found", status=404)
    return web.FileResponse(target, headers={"Cache-Control": "no-store"})


# --------------------------------------------------------------------------
# 组装
# --------------------------------------------------------------------------


def create_app(
    project_root: Path | str = ".", *, token: str | None = None
) -> web.Application:
    """token 只给测试用；正常启动每次随机生成。"""
    app = web.Application(
        middlewares=[
            lang_middleware,
            local_only_middleware,
            request_guard_middleware,
            error_middleware,
        ]
    )
    app[PROJECT_ROOT] = Path(project_root).resolve()
    app[UI_TOKEN] = token or secrets.token_urlsafe(32)

    app.router.add_get("/", index)
    app.router.add_get("/api/options", api_options)
    app.router.add_get("/api/bots", api_list_bots)
    app.router.add_post("/api/bots", api_create_bot)
    # import 要在 {name} 通配之前注册，否则 /api/bots/import 会被当成 name=import
    app.router.add_post("/api/bots/import", api_import_bot)
    app.router.add_get("/api/bots/{name}", api_read_bot)
    app.router.add_get("/api/bots/{name}/export", api_export_bot)
    app.router.add_put("/api/bots/{name}", api_save_bot)
    app.router.add_delete("/api/bots/{name}", api_delete_bot)
    app.router.add_post("/api/bots/{name}/validate", api_validate_bot)
    app.router.add_post("/api/bots/{name}/probe/mcp", api_probe_mcp)
    app.router.add_post("/api/bots/{name}/probe/wecom", api_probe_wecom)
    app.router.add_post("/api/bots/{name}/preview", api_preview)
    app.router.add_post("/api/bots/{name}/preview/stream", api_preview_stream)
    app.router.add_post("/api/bots/{name}/preview/reset", api_preview_reset)
    app.router.add_post(
        "/api/bots/{name}/preview/upload", api_preview_upload, name=UPLOAD_ROUTE_NAME
    )
    app.router.add_get("/api/bots/{name}/preview/artifact/{token}", api_preview_artifact)
    app.router.add_get("/api/bots/{name}/usage", api_usage)
    app.router.add_post("/api/prompt/check", api_check_prompt)
    app.router.add_get("/api/skills", api_list_skills)
    app.router.add_post("/api/skills", api_upload_skill)
    app.router.add_delete("/api/skills/{name}", api_delete_skill)

    if STATIC_DIR.is_dir():
        app.router.add_static("/static/", STATIC_DIR, name="static")

    return app


def serve(
    project_root: Path | str = ".",
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
) -> None:
    """启动配置页面，阻塞直到 Ctrl+C"""
    if _hostname(host) not in LOOPBACK_HOSTNAMES:
        # 这个页面没有登录、能读写密钥，只能当本机小工具用
        print(f"\n拒绝启动：配置页面只能监听本机回环地址（127.0.0.1 / localhost / ::1），收到的是 {host}")
        raise SystemExit(2)
    root = Path(project_root).resolve()
    url = f"http://{host}:{port}/"

    print()
    print("=" * 62)
    print("  botkit 配置页面已启动")
    print()
    print(f"  在浏览器里打开： {url}")
    print(f"  Agent 目录：     {root / 'bots'}")
    print()
    print("  只有这台机器能访问。按 Ctrl+C 停止。")
    print("=" * 62)
    print()

    if open_browser:
        _open_browser_later(url)

    app = create_app(root)
    try:
        web.run_app(app, host=host, port=port, print=None)
    except OSError as e:
        # 端口被占用是最常见的启动失败原因
        print(f"\n启动失败：{e}")
        print(f"端口 {port} 可能被占用。换一个：python -m botkit ui --port {port + 1}")
        raise SystemExit(1) from e
    except KeyboardInterrupt:
        pass
    finally:
        print("\n配置页面已停止。")


def _open_browser_later(url: str, delay: float = 0.8) -> None:
    """等服务起来再开浏览器，否则会打开一个连不上的页面"""
    import threading
    import webbrowser

    def opener() -> None:
        try:
            webbrowser.open(url)
        except Exception:
            logger.debug("自动打开浏览器失败（忽略）", exc_info=True)

    threading.Timer(delay, opener).start()
