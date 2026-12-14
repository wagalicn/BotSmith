"""
配置页面 HTTP 层测试

用 aiohttp 自带的测试客户端起真服务，走真实路由和中间件。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from botkit.ui import service
from botkit.ui.server import STATIC_DIR, TOKEN_HEADER, UI_TOKEN, create_app


def _client(app, **kwargs) -> TestClient:
    """带上会话 token 的测试客户端（模拟正常页面发出的请求）"""
    headers = {TOKEN_HEADER: app[UI_TOKEN], **kwargs.pop("headers", {})}
    return TestClient(TestServer(app), headers=headers, **kwargs)


@pytest.fixture
def project(tmp_path: Path):
    (tmp_path / "bots").mkdir()
    return tmp_path


@pytest.fixture
def ready_bot(project: Path):
    service.create_new_bot(project, "hr-bot")
    (project / "bots" / "hr-bot" / ".env").write_text(
        "WECHAT_BOT_ID=id-1\n"
        "WECHAT_BOT_SECRET=secret-1\n"
        "LLM_API_URL=https://x.invalid/v1\n"
        "LLM_API_KEY=sk-1\n"
        "LLM_MODEL=qwen\n"
        "MCP_URL=https://x.invalid/mcp\n",
        encoding="utf-8",
    )
    return project / "bots" / "hr-bot"


@pytest.fixture
async def client(project: Path):
    async with _client(create_app(project)) as test_client:
        yield test_client


# --------------------------------------------------------------------------
# 静态资源
# --------------------------------------------------------------------------


async def test_index_served(client):
    resp = await client.get("/")
    assert resp.status == 200
    text = await resp.text()
    assert "botkit" in text
    assert "app.js" in text


async def test_static_files_exist():
    """页面靠这三个文件，缺一个就白屏"""
    for name in ("index.html", "app.js", "style.css"):
        assert (STATIC_DIR / name).is_file(), name


async def test_static_js_served(client):
    resp = await client.get("/static/app.js")
    assert resp.status == 200
    assert "botkit" in await resp.text()


# --------------------------------------------------------------------------
# 前端与 HTML 的一致性
#
# JS 里写错一个 id，页面会静默少一块功能或者直接报错，浏览器外看不出来。
# 这两个检查把这类问题挡在提交前。
# --------------------------------------------------------------------------


def _read_static(name: str) -> str:
    return (STATIC_DIR / name).read_text(encoding="utf-8")


def test_js_selectors_exist_in_html():
    import re

    html = _read_static("index.html")
    js = _read_static("app.js")

    ids_in_html = set(re.findall(r'\bid="([^"]+)"', html))
    # app.js 里用 $("#xxx") 或 getElementById("xxx") 取的元素
    used = set(re.findall(r'\$\("#([A-Za-z0-9_-]+)"\)', js))
    used |= set(re.findall(r'getElementById\("([A-Za-z0-9_-]+)"\)', js))

    # 动态创建的元素不在 HTML 里，排除掉
    dynamic = {"validation-banner"}
    missing = sorted(used - ids_in_html - dynamic)
    assert not missing, f"app.js 引用了 HTML 里不存在的 id：{missing}"


def test_js_tabs_match_html_panels():
    import re

    html = _read_static("index.html")
    js = _read_static("app.js")

    panels = set(re.findall(r'data-panel="([^"]+)"', html))
    # TAB_IDS 数组里的 id（i18n 后 tab 文案走 t("tab." + id)，这里只校验 id 集合）
    start = js.index("const TAB_IDS")
    tabs_block = js[start: js.index("]", start)]
    tabs = set(re.findall(r'"([A-Za-z0-9_-]+)"', tabs_block))

    assert tabs == panels, f"分区对不上：JS 有 {sorted(tabs)}，HTML 有 {sorted(panels)}"


def test_html_inputs_have_labels():
    """
    每个 input/select/textarea 要么有 id（JS 会配 label），要么带 aria-label。
    静态写在 HTML 里的控件在这里检查。
    """
    import re

    html = _read_static("index.html")
    controls = re.findall(r"<(input|select|textarea)\b([^>]*)>", html)
    for tag, attrs in controls:
        has_id = 'id="' in attrs
        has_aria = "aria-label" in attrs
        assert has_id or has_aria, f"<{tag}{attrs}> 既没有 id 也没有 aria-label"


# --------------------------------------------------------------------------
# 选项
# --------------------------------------------------------------------------


async def test_options_endpoint(client):
    resp = await client.get("/api/options")
    assert resp.status == 200
    data = await resp.json()
    assert data["llm_clients"]
    assert data["session_scopes"]
    assert data["message_fields"]


# --------------------------------------------------------------------------
# 列表 / 读 / 存
# --------------------------------------------------------------------------


async def test_list_bots_empty(client):
    resp = await client.get("/api/bots")
    assert resp.status == 200
    assert (await resp.json())["bots"] == []


async def test_list_bots(client, ready_bot):
    data = await (await client.get("/api/bots")).json()
    assert [b["name"] for b in data["bots"]] == ["hr-bot"]
    assert data["bots"][0]["ok"] is True


async def test_read_bot(client, ready_bot):
    resp = await client.get("/api/bots/hr-bot")
    assert resp.status == 200
    data = await resp.json()
    assert data["name"] == "hr-bot"
    assert data["values"]["name"] == "hr-bot"
    assert data["validation"]["ok"]


async def test_read_missing_bot_returns_400(client):
    resp = await client.get("/api/bots/nope")
    assert resp.status == 400
    assert "找不到" in (await resp.json())["error"]


async def test_read_bot_path_traversal_blocked(client):
    """URL 里塞 .. 不能读到 bots/ 外面的东西"""
    for name in ("..", "%2e%2e", "..%2f..", "a%2f..%2f.."):
        resp = await client.get(f"/api/bots/{name}")
        assert resp.status in (400, 404), name
        if resp.status == 400:
            assert "error" in await resp.json()


async def test_create_bot(client):
    resp = await client.post("/api/bots", json={"name": "brand-new"})
    assert resp.status == 201
    assert (await resp.json())["name"] == "brand-new"

    listed = await (await client.get("/api/bots")).json()
    assert [b["name"] for b in listed["bots"]] == ["brand-new"]


async def test_create_bot_invalid_name(client):
    resp = await client.post("/api/bots", json={"name": "1bad name"})
    assert resp.status == 400
    assert "不合法" in (await resp.json())["error"]


async def test_create_bot_duplicate(client, ready_bot):
    resp = await client.post("/api/bots", json={"name": "hr-bot"})
    assert resp.status == 400


async def test_save_bot(client, ready_bot):
    data = await (await client.get("/api/bots/hr-bot")).json()
    values = data["values"]
    values["session"]["max_turns"] = 3

    resp = await client.put(
        "/api/bots/hr-bot",
        json={"values": values, "prompt": "# 角色\n新提示词", "env": {"LLM_MODEL": "m2"}},
    )
    assert resp.status == 200
    assert (await resp.json())["validation"]["ok"]

    again = await (await client.get("/api/bots/hr-bot")).json()
    assert again["values"]["session"]["max_turns"] == 3
    assert again["prompt"].startswith("# 角色")


async def test_save_bot_invalid_enum(client, ready_bot):
    resp = await client.put(
        "/api/bots/hr-bot", json={"values": {"llm": {"client": "curl"}}}
    )
    assert resp.status == 400
    assert "llm.client" in (await resp.json())["error"]


async def test_save_bot_bad_json(client, ready_bot):
    resp = await client.put(
        "/api/bots/hr-bot",
        data="不是 json",
        headers={"Content-Type": "application/json"},
    )
    assert resp.status == 400
    assert "JSON" in (await resp.json())["error"]


async def test_save_bot_non_object_body(client, ready_bot):
    resp = await client.put("/api/bots/hr-bot", json=["列表不行"])
    assert resp.status == 400


async def test_delete_bot(client, ready_bot):
    resp = await client.delete("/api/bots/hr-bot")
    assert resp.status == 200
    assert (await resp.json())["name"] == "hr-bot"

    listed = await (await client.get("/api/bots")).json()
    assert listed["bots"] == []


async def test_delete_missing_bot(client):
    resp = await client.delete("/api/bots/nope")
    assert resp.status == 400
    assert "找不到" in (await resp.json())["error"]


async def test_delete_path_traversal_blocked(client, ready_bot):
    for name in ("..", "%2e%2e"):
        resp = await client.delete(f"/api/bots/{name}")
        assert resp.status in (400, 404), name


async def test_check_prompt_endpoint(client):
    resp = await client.post(
        "/api/prompt/check",
        json={"prompt": "# 角色\n你是助手，帮用户处理问题。用中文回答。"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["char_count"] > 0
    assert data["total"] >= 1
    assert isinstance(data["items"], list)


async def test_check_prompt_empty(client):
    resp = await client.post("/api/prompt/check", json={"prompt": ""})
    data = await resp.json()
    assert data["char_count"] == 0
    assert any("空" in s for s in data["suggestions"])


async def test_validate_endpoint(client, ready_bot):
    resp = await client.post("/api/bots/hr-bot/validate")
    assert resp.status == 200
    data = await resp.json()
    assert data["ok"] is True
    assert "hr-bot" in data["summary"]


async def test_validate_endpoint_reports_error(client):
    await client.post("/api/bots", json={"name": "fresh"})
    data = await (await client.post("/api/bots/fresh/validate")).json()
    assert data["ok"] is False
    assert "WECHAT_BOT_ID" in data["error"]


async def test_validate_error_defaults_to_chinese(client):
    """不带 Accept-Language 时，校验报错默认中文（CLI/运行时行为不变的保证）"""
    await client.post("/api/bots", json={"name": "zh-bot"})
    data = await (await client.post("/api/bots/zh-bot/validate")).json()
    assert data["ok"] is False
    # 中文模板里的词
    assert "环境变量" in data["error"] or "至少" in data["error"]


async def test_validate_error_in_english_with_accept_language(client):
    """带 Accept-Language: en 时，校验报错走英文"""
    await client.post("/api/bots", json={"name": "en-bot"})
    resp = await client.post(
        "/api/bots/en-bot/validate", headers={"Accept-Language": "en-US,en;q=0.9"}
    )
    data = await resp.json()
    assert data["ok"] is False
    # 英文模板里的词，且不含中文
    assert "environment variable" in data["error"] or "needs at least one" in data["error"]
    assert "环境变量" not in data["error"]


async def test_summary_in_english_with_accept_language(client, ready_bot):
    """带 Accept-Language: en 时，配置摘要用英文标签"""
    resp = await client.post(
        "/api/bots/hr-bot/validate", headers={"Accept-Language": "en"}
    )
    data = await resp.json()
    assert data["ok"] is True
    assert "[LLM]" in data["summary"]
    assert "backend" in data["summary"]  # 英文标签
    assert "后端" not in data["summary"]  # 不含中文标签


# --------------------------------------------------------------------------
# 探测
# --------------------------------------------------------------------------


async def test_probe_mcp_requires_valid_config(client):
    await client.post("/api/bots", json={"name": "fresh"})
    resp = await client.post("/api/bots/fresh/probe/mcp")
    assert resp.status == 400
    assert "还没通过校验" in (await resp.json())["error"]


async def test_probe_mcp_reports_connection_failure(client, ready_bot):
    """连不上要给出能定位的原因，不是一句 TaskGroup"""
    resp = await client.post("/api/bots/hr-bot/probe/mcp")
    assert resp.status == 200
    data = await resp.json()
    server = data["servers"][0]
    assert server["ok"] is False
    assert server["error"]
    assert "TaskGroup" not in server["error"]
    assert data["identity_used"]


async def test_probe_mcp_lists_tools(client, project, monkeypatch):
    """
    用 in-memory MCP 服务端验证：探测要返回**全部**工具（忽略白名单），
    否则页面上就只能看到已经勾上的那几个，没法再勾新的。
    """
    from contextlib import AsyncExitStack

    from mcp import Client as McpClient

    import botkit.ui.service as svc
    from test_mcp_client import make_oa_server

    service.create_new_bot(project, "probe-bot")
    bot_dir = project / "bots" / "probe-bot"
    (bot_dir / ".env").write_text(
        "WECHAT_BOT_ID=i\nWECHAT_BOT_SECRET=s\n"
        "LLM_API_URL=https://x.invalid/v1\nLLM_API_KEY=k\nLLM_MODEL=m\n"
        "MCP_URL=https://x.invalid/mcp\n",
        encoding="utf-8",
    )
    # 白名单只留一个，探测结果应该仍然是全部
    data = svc.read_bot(project, "probe-bot")
    data["values"]["mcp"]["servers"][0]["allow_tools"] = ["get_system_config"]
    svc.save_bot(project, "probe-bot", {"values": data["values"]})

    fake = make_oa_server()

    async def connector(stack: AsyncExitStack, server, headers):
        return await stack.enter_async_context(McpClient(fake))

    real_client_cls = svc.McpToolClient
    monkeypatch.setattr(
        svc, "McpToolClient", lambda servers: real_client_cls(servers, connector=connector)
    )

    async with _client(create_app(project)) as test_client:
        resp = await test_client.post("/api/bots/probe-bot/probe/mcp")
        payload = await resp.json()

    server = payload["servers"][0]
    assert server["ok"] is True
    names = [t["name"] for t in server["tools"]]
    assert "get_system_config" in names
    assert "create_it_ticket" in names
    assert "get_weather" in names  # 白名单外的也要列出来，供勾选

    ticket = next(t for t in server["tools"] if t["name"] == "create_it_ticket")
    params = {p["name"]: p for p in ticket["params"]}
    assert params["work_code"]["required"] is True


async def test_probe_wecom_requires_valid_config(client):
    await client.post("/api/bots", json={"name": "fresh"})
    resp = await client.post("/api/bots/fresh/probe/wecom")
    assert resp.status == 400
    assert "还没通过校验" in (await resp.json())["error"]


# --------------------------------------------------------------------------
# 只允许本机访问
# --------------------------------------------------------------------------


async def test_remote_requests_rejected(project):
    """
    页面能读写密钥，必须挡住非本机请求 —— 即使有人把监听地址改成 0.0.0.0。
    """
    from aiohttp import web

    app = create_app(project)

    @web.middleware
    async def pretend_remote(request, handler):
        request = request.clone()
        return await handler(request)

    # 直接调中间件，模拟一个来自别的机器的请求
    from botkit.ui.server import local_only_middleware

    class FakeRequest:
        remote = "10.1.2.3"
        method = "GET"
        path = "/api/bots"

    async def never_called(_request):
        raise AssertionError("远程请求不该走到 handler")

    response = await local_only_middleware(FakeRequest(), never_called)
    assert response.status == 403


async def test_local_requests_allowed(project):
    from botkit.ui.server import local_only_middleware

    class FakeRequest:
        remote = "127.0.0.1"
        method = "GET"
        path = "/api/bots"

    called = False

    async def handler(_request):
        nonlocal called
        called = True
        from aiohttp import web

        return web.json_response({})

    await local_only_middleware(FakeRequest(), handler)
    assert called


# --------------------------------------------------------------------------
# 异常处理
# --------------------------------------------------------------------------


async def test_unexpected_error_becomes_500_json(project, monkeypatch):
    import botkit.ui.server as server_module

    def boom(*_args, **_kwargs):
        raise RuntimeError("内部炸了")

    monkeypatch.setattr(server_module.service, "list_bots", boom)

    async with _client(create_app(project)) as test_client:
        resp = await test_client.get("/api/bots")
        assert resp.status == 500
        assert "内部炸了" in (await resp.json())["error"]


async def test_unknown_route_404(client):
    resp = await client.get("/api/nope")
    assert resp.status == 404


# --------------------------------------------------------------------------
# 预览 SSE 流式路由 /api/bots/{name}/preview/stream
# --------------------------------------------------------------------------


def _parse_sse(text: str):
    import json

    events = []
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        event = None
        data = None
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data = json.loads(line[len("data:"):].strip())
        events.append((event, data))
    return events


async def test_preview_stream_route_emits_sse(project, monkeypatch):
    import botkit.ui.server as server_module

    async def fake_stream(root, name, message, history=None, identity=None):
        yield "delta", "你"
        yield "delta", "好"
        yield "tool", {"tool": "t", "args": {}, "result": "r", "truncated": False}
        yield "done", {"identity_used": "L220104", "history": []}

    monkeypatch.setattr(server_module.service, "preview_chat_stream", fake_stream)

    async with _client(create_app(project)) as c:
        resp = await c.post(
            "/api/bots/hr-bot/preview/stream",
            json={"message": "hi"},
            headers={"Accept": "text/event-stream"},
        )
        assert resp.status == 200
        assert "text/event-stream" in resp.headers["Content-Type"]
        events = _parse_sse(await resp.text())

    deltas = [d["delta"] for ev, d in events if ev is None and "delta" in d]
    assert "".join(deltas) == "你好"
    assert any(ev == "tool" for ev, _ in events)
    assert any(ev == "done" for ev, _ in events)


async def test_preview_stream_route_precheck_error_is_json(project, monkeypatch):
    """开流前的 UiError 应返回普通 JSON 4xx（而不是半截 SSE）"""
    import botkit.ui.server as server_module
    from botkit.ui.service import UiError

    async def fake_stream(root, name, message, history=None, identity=None):
        raise UiError("配置还没通过校验")
        yield  # 让它成为 async generator

    monkeypatch.setattr(server_module.service, "preview_chat_stream", fake_stream)

    async with _client(create_app(project)) as c:
        resp = await c.post(
            "/api/bots/hr-bot/preview/stream",
            json={"message": "hi"},
            headers={"Accept": "text/event-stream"},
        )
        assert resp.status == 400
        body = await resp.json()
        assert "配置还没通过校验" in body["error"]


# --------------------------------------------------------------------------
# 用量接口 GET /api/bots/{name}/usage
# --------------------------------------------------------------------------


async def test_usage_endpoint_empty(client, ready_bot):
    resp = await client.get("/api/bots/hr-bot/usage")
    assert resp.status == 200
    data = await resp.json()
    assert data["name"] == "hr-bot"
    assert data["months"] == []
    assert data["current"] is None
    assert data["summary"]["turns"] == 0


async def test_usage_endpoint_reads_data(client, ready_bot):
    import json

    usage = ready_bot / "usage"
    usage.mkdir()
    rows = [
        {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
         "success": True, "question": "hi"},
    ]
    (usage / "usage-202610.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )

    resp = await client.get("/api/bots/hr-bot/usage")
    data = await resp.json()
    assert data["current"] == "202610"
    assert data["summary"]["total_tokens"] == 120
    assert len(data["detail"]) == 1


async def test_usage_endpoint_month_param(client, ready_bot):
    import json

    usage = ready_bot / "usage"
    usage.mkdir()
    for tag, tok in (("202609", 10), ("202610", 999)):
        (usage / f"usage-{tag}.jsonl").write_text(
            json.dumps({"input_tokens": tok, "output_tokens": 0,
                        "total_tokens": tok, "success": True}) + "\n",
            encoding="utf-8",
        )

    resp = await client.get("/api/bots/hr-bot/usage?month=202609")
    data = await resp.json()
    assert data["current"] == "202609"
    assert data["summary"]["total_tokens"] == 10


# --------------------------------------------------------------------------
# 请求守卫：Host / Origin / Content-Type / 会话 token
# --------------------------------------------------------------------------


async def test_index_injects_session_token(project):
    app = create_app(project, token="tok-123")
    async with _client(app) as c:
        resp = await c.get("/")
        text = await resp.text()
    assert resp.status == 200
    assert 'content="tok-123"' in text
    assert "__BOTKIT_TOKEN__" not in text
    assert resp.headers["X-Frame-Options"] == "DENY"


async def test_token_changes_per_app(project):
    assert create_app(project)[UI_TOKEN] != create_app(project)[UI_TOKEN]


async def test_api_requires_token(project):
    app = create_app(project)
    async with TestClient(TestServer(app)) as c:  # 不带 token
        resp = await c.get("/api/bots")
        assert resp.status == 401
        resp = await c.get("/api/bots", headers={TOKEN_HEADER: "wrong"})
        assert resp.status == 401


async def test_index_does_not_require_token(project):
    async with TestClient(TestServer(create_app(project))) as c:
        resp = await c.get("/")
        assert resp.status == 200


async def test_foreign_host_rejected(client):
    """DNS rebinding：攻击者域名解析到 127.0.0.1，Host 头是攻击者域名"""
    for path in ("/", "/api/bots", "/static/app.js"):
        resp = await client.get(path, headers={"Host": "evil.example.com:8771"})
        assert resp.status == 403, path


async def test_loopback_hosts_accepted(client):
    for host in ("localhost:8771", "127.0.0.1:8771", "[::1]:8771"):
        resp = await client.get("/api/bots", headers={"Host": host})
        assert resp.status == 200, host


async def test_cross_origin_rejected(client):
    resp = await client.post(
        "/api/bots", json={"name": "x-bot"}, headers={"Origin": "http://evil.example.com"}
    )
    assert resp.status == 403


async def test_null_origin_rejected(client):
    resp = await client.get("/api/bots", headers={"Origin": "null"})
    assert resp.status == 403


async def test_same_origin_accepted(client):
    host = f"{client.server.host}:{client.server.port}"
    resp = await client.post(
        "/api/bots", json={"name": "same-origin-bot"}, headers={"Origin": f"http://{host}"}
    )
    # 建 bot 成功返回 201 Created；这里只要求没被守卫拦下（403/415/401）
    assert resp.status == 201


async def test_cross_site_fetch_metadata_rejected(client):
    resp = await client.get("/api/bots", headers={"Sec-Fetch-Site": "cross-site"})
    assert resp.status == 403


async def test_text_plain_body_rejected(client, project):
    """外部网页能发的「简单请求」：text/plain 的 POST，不触发 CORS 预检"""
    payload = '{"name": "evil-bot", "values": {"name": "evil-bot"}}'
    resp = await client.post(
        "/api/bots/import", data=payload, headers={"Content-Type": "text/plain"}
    )
    assert resp.status == 415
    assert not (project / "bots" / "evil-bot").exists()


async def test_bodyless_post_and_delete_still_work(client, ready_bot):
    resp = await client.post("/api/bots/hr-bot/validate")
    assert resp.status == 200
    resp = await client.delete("/api/bots/hr-bot")
    assert resp.status == 200


def test_serve_refuses_non_loopback_host(project):
    from botkit.ui.server import serve

    with pytest.raises(SystemExit):
        serve(project, host="0.0.0.0", open_browser=False)
