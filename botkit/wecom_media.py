"""
企微里用户发来的文件和图片。

企微智能机器人的文件、图片不在消息里，消息只带一个下载地址（企微云存储，几分钟内有效）
和 AES 密钥，文件本身是加密的。所以收到消息就要立刻下载、解密，不能等模型用到时再取。

- 文件（message.file）：存进该会话的目录，登记进产出物清单，回一句「已收到」，不调模型。
  存储、限额、编码转换、重名改名都走 LocalToolbox.save_uploads，和预览上传同一个入口。
- 图片（message.image）和图文混排（message.mixed）：校验确实是图片后，连同文字一起交给模型
  （要开 llm.vision）。开了本地工具时图片也存一份进会话目录留档。

下载自己做而不是用 SDK 的 download_file：SDK 会把整个响应读进内存，没有大小上限。
这里边读边数，超过单文件上限立刻中止；只借用 SDK 的解密函数。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator
from urllib.parse import unquote, urlparse

from botkit.local_tools import LocalToolError

logger = logging.getLogger("botkit.wecom_media")

DOWNLOAD_TIMEOUT_SECONDS = 60
# 一条图文混排消息最多处理几张图，多出来的忽略并告诉用户
MAX_IMAGES_PER_MESSAGE = 4
# 引用的文字最多带多少字符给模型
MAX_QUOTE_TEXT_CHARS = 3000
# 只有图片、没有文字时，交给模型的那句话
IMAGE_ONLY_TEXT = "（用户发来了图片，没有附文字。请看图并回应。）"

TEXT_NO_LOCAL_TOOLS = (
    "这个 Agent 没有开启本地工具，收不了文件。请让管理员在配置页「工具」页启用本地工具。"
)
TEXT_NO_VISION = (
    "这个 Agent 用的模型没有开启识图（llm.vision），暂时看不了图片。可以把图里的内容用文字发给我。"
)
TEXT_DOWNLOAD_FAILED = "文件没能从企业微信取下来（可能已过期或网络问题），请重新发一次。"


class MediaError(Exception):
    """下载、解密、校验失败。消息可以直接给用户看。"""


# (url, aeskey, 上限字节) -> (解密后的内容, 文件名或 None)
Downloader = Callable[[str, str, int], Awaitable[tuple[bytes, str | None]]]


def detect_image(data: bytes) -> str | None:
    """按文件头判断图片格式，返回 MIME；不是支持的图片返回 None。不信任对方给的扩展名。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _filename_from_header(value: str) -> str | None:
    m = re.search(r"filename\*=UTF-8''([^;\s]+)", value, re.IGNORECASE)
    if m:
        return unquote(m.group(1))
    m = re.search(r'filename="?([^";]+)"?', value, re.IGNORECASE)
    return unquote(m.group(1)).strip() if m else None


async def download_media(url: str, aeskey: str, max_bytes: int) -> tuple[bytes, str | None]:
    """
    下载并解密企微的文件或图片。只接受 https；边读边数，超过 max_bytes（加上加密填充的
    余量）立刻中止。失败抛 MediaError。
    """
    import aiohttp

    if urlparse(url).scheme != "https":
        raise MediaError("文件地址不是 https，已拒绝")
    # AES-CBC 加密会补齐到 16 字节，多留一点余量
    limit = max_bytes + 64
    try:
        timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, allow_redirects=False) as resp:
                if resp.status != 200:
                    raise MediaError(f"下载失败（HTTP {resp.status}）")
                declared = resp.content_length
                if declared is not None and declared > limit:
                    raise MediaError(f"文件有 {declared} 字节，超过单文件上限 {max_bytes} 字节")
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    buf += chunk
                    if len(buf) > limit:
                        raise MediaError(f"文件超过单文件上限 {max_bytes} 字节")
                filename = _filename_from_header(resp.headers.get("Content-Disposition", ""))
    except MediaError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        raise MediaError(TEXT_DOWNLOAD_FAILED) from e

    if not aeskey:
        raise MediaError("消息里没有解密密钥，取不到文件内容")
    try:
        from aibot.crypto_utils import decrypt_file

        data = decrypt_file(bytes(buf), aeskey)
    except Exception as e:
        raise MediaError("文件解密失败，请重新发一次") from e
    if len(data) > max_bytes:
        raise MediaError(f"文件有 {len(data)} 字节，超过单文件上限 {max_bytes} 字节")
    return data, filename


class KeyedLocks:
    """
    按会话加锁：同一个会话的消息按到达顺序一条一条处理。用户发完文件紧接着问
    「总结一下」时，保证文件先存完、再处理这句话。不同会话互不影响。用完的锁会被回收。
    """

    def __init__(self) -> None:
        self._locks: dict[str, list[Any]] = {}

    @asynccontextmanager
    async def hold(self, key: str) -> AsyncIterator[None]:
        slot = self._locks.get(key)
        if slot is None:
            slot = self._locks[key] = [asyncio.Lock(), 0]
        slot[1] += 1
        try:
            async with slot[0]:
                yield
        finally:
            slot[1] -= 1
            if slot[1] == 0:
                self._locks.pop(key, None)

    def __len__(self) -> int:
        return len(self._locks)


def _media(body: dict[str, Any], kind: str) -> tuple[str, str]:
    item = body.get(kind) or {}
    return str(item.get("url") or ""), str(item.get("aeskey") or "")


def _toolbox(pipeline: Any) -> Any:
    return getattr(getattr(pipeline.engine, "mcp", None), "local_toolbox", None)


async def handle_file(
    pipeline: Any, frame: dict[str, Any], download: Downloader = download_media
) -> str:
    """企微文件消息：下载、解密、存进会话目录。返回要回复给用户的话。"""
    auth = await pipeline.authorize(frame)
    if isinstance(auth, str):
        return auth
    _, session_key = auth
    toolbox = _toolbox(pipeline)
    if not toolbox:
        return TEXT_NO_LOCAL_TOOLS

    url, aeskey = _media(frame.get("body") or {}, "file")
    max_bytes = pipeline.config.local_tools.max_file_bytes
    try:
        data, filename = await download(url, aeskey, max_bytes)
    except MediaError as e:
        logger.warning("接收企微文件失败：%s", e)
        return str(e)
    if not filename:
        return "取不到文件名，无法判断文件类型。请改个带扩展名的名字再发。"
    try:
        saved = await asyncio.to_thread(toolbox.save_uploads, session_key, [(filename, data)])
    except LocalToolError as e:
        return f"这个文件没有收下：{e}"

    f = saved[0]
    lines = [f"已收到 {f['name']}（{_size(f['size'])}）。接下来可以直接问我关于它的问题。"]
    if f.get("renamed_from"):
        lines.append(f"已有同名文件，存成了 {f['name']}。")
    if f.get("converted_from"):
        lines.append(f"文件原来是 {f['converted_from']} 编码，已转成 UTF-8。")
    logger.info("已接收企微文件 %s 到会话 %s", f["path"], session_key)
    return "\n".join(lines)


async def collect_images(
    pipeline: Any,
    frame: dict[str, Any],
    session_key: str,
    items: list[tuple[str, str]],
    download: Downloader = download_media,
) -> tuple[list[dict[str, str]], list[str], list[str]]:
    """
    下载、解密并校验一组图片。返回 (交给模型的图片, 存档的相对路径, 给用户的提示)。
    单张失败不影响其他张。开了本地工具时存一份进会话目录。
    """
    max_bytes = pipeline.config.local_tools.max_file_bytes
    toolbox = _toolbox(pipeline)
    images: list[dict[str, str]] = []
    saved: list[str] = []
    notes: list[str] = []
    if len(items) > MAX_IMAGES_PER_MESSAGE:
        notes.append(f"一条消息最多看 {MAX_IMAGES_PER_MESSAGE} 张图，后面的没有处理。")
        items = items[:MAX_IMAGES_PER_MESSAGE]
    msgid = str((frame.get("body") or {}).get("msgid") or "")[:12] or "image"
    for i, (url, aeskey) in enumerate(items):
        try:
            data, _ = await download(url, aeskey, max_bytes)
        except MediaError as e:
            notes.append(f"第 {i + 1} 张图片没取到：{e}")
            continue
        mime = detect_image(data)
        if mime is None:
            notes.append(f"第 {i + 1} 张不是支持的图片格式（只支持 PNG、JPEG、GIF、WebP）。")
            continue
        images.append({"mime": mime, "b64": base64.b64encode(data).decode("ascii")})
        if toolbox:
            stem = msgid if len(items) == 1 else f"{msgid}-{i + 1}"
            try:
                saved.append(await asyncio.to_thread(toolbox.save_image, session_key, data, mime, stem))
            except LocalToolError as e:
                logger.warning("图片存档失败（不影响看图）：%s", e)
    return images, saved, notes


@dataclass
class ParsedMessage:
    """一条企微消息里取出来的内容：用户自己写的文字、要看的图片、引用带来的东西。"""

    texts: list[str] = field(default_factory=list)
    items: list[tuple[str, str]] = field(default_factory=list)  # 图片 (url, aeskey)，引用的排在前面
    quote_files: list[tuple[str, str]] = field(default_factory=list)  # 引用的文件 (url, aeskey)
    quote_notes: list[str] = field(default_factory=list)  # 给模型看的说明（引用的文字、不支持的类型等）


def _clip(text: str) -> str:
    text = text.strip()
    return text if len(text) <= MAX_QUOTE_TEXT_CHARS else text[:MAX_QUOTE_TEXT_CHARS] + "……（引用内容过长，已截断）"


def _walk_quote(quote: dict[str, Any], out: ParsedMessage) -> None:
    """
    解析 body.quote（用户引用的那条消息）。

    结构和消息本身一样：{"msgtype": "image", "image": {url, aeskey}}，
    文字是 text.content，语音是 voice.content（企微已转成文字），图文混排是 mixed.msg_item，
    文件是 file.{url, aeskey}。视频等其他类型取不到内容，只给模型一句说明。
    """
    kind = quote.get("msgtype")
    if kind == "text":
        content = _clip(str((quote.get("text") or {}).get("content") or ""))
        if content:
            out.quote_notes.append(f"（用户引用了一条消息：{content}）")
    elif kind == "voice":
        content = _clip(str((quote.get("voice") or {}).get("content") or ""))
        out.quote_notes.append(
            f"（用户引用了一条语音，转写内容：{content}）" if content else "（用户引用了一条语音，没有转写文字）"
        )
    elif kind == "image":
        url, aeskey = _media(quote, "image")
        if url:
            out.items.append((url, aeskey))
            out.quote_notes.append("（用户引用了一张图片）")
    elif kind == "file":
        url, aeskey = _media(quote, "file")
        if url:
            out.quote_files.append((url, aeskey))
    elif kind == "mixed":
        parts: list[str] = []
        for item in ((quote.get("mixed") or {}).get("msg_item") or []):
            if not isinstance(item, dict):
                continue
            if item.get("msgtype") == "text":
                content = ((item.get("text") or {}).get("content") or "").strip()
                if content:
                    parts.append(content)
            elif item.get("msgtype") == "image":
                url, aeskey = _media(item, "image")
                if url:
                    out.items.append((url, aeskey))
        n_img = sum(1 for it in ((quote.get("mixed") or {}).get("msg_item") or [])
                    if isinstance(it, dict) and it.get("msgtype") == "image")
        note = "（用户引用了一条图文消息"
        if parts:
            note += f"，文字：{_clip(chr(10).join(parts))}"
        if n_img:
            note += f"，含 {n_img} 张图片"
        out.quote_notes.append(note + "）")
    elif kind:
        out.quote_notes.append(f"（用户引用了一条「{kind}」类型的消息，这种类型的内容读取不到）")


def parse_message(body: dict[str, Any]) -> ParsedMessage:
    """取出一条文字 / 图片 / 图文混排消息里的文字、图片，以及它引用的内容。"""
    out = ParsedMessage()
    quote = body.get("quote")
    if isinstance(quote, dict):
        _walk_quote(quote, out)

    msgtype = body.get("msgtype")
    if msgtype == "text":
        content = ((body.get("text") or {}).get("content") or "").strip()
        if content:
            out.texts.append(content)
    elif msgtype == "image":
        out.items.append(_media(body, "image"))
    elif msgtype == "mixed":
        for item in ((body.get("mixed") or {}).get("msg_item") or []):
            if not isinstance(item, dict):
                continue
            if item.get("msgtype") == "text":
                content = ((item.get("text") or {}).get("content") or "").strip()
                if content:
                    out.texts.append(content)
            elif item.get("msgtype") == "image":
                out.items.append(_media(item, "image"))
    return out


async def _save_quoted_file(
    pipeline: Any, session_key: str, url: str, aeskey: str, download: Downloader
) -> str:
    """把引用的文件存进会话目录，返回一句给模型看的说明（成功和失败都说清楚）。"""
    toolbox = _toolbox(pipeline)
    if not toolbox:
        return "（用户引用了一个文件，但这个 Agent 没有启用本地工具，不能接收文件）"
    try:
        data, filename = await download(url, aeskey, pipeline.config.local_tools.max_file_bytes)
    except MediaError as e:
        logger.warning("接收引用的企微文件失败：%s", e)
        return f"（用户引用了一个文件，但没取到：{e}）"
    if not filename:
        return "（用户引用了一个文件，但取不到文件名，没法判断文件类型）"
    try:
        saved = await asyncio.to_thread(toolbox.save_uploads, session_key, [(filename, data)])
    except LocalToolError as e:
        return f"（用户引用了文件 {filename}，但没有收下：{e}）"
    f = saved[0]
    logger.info("已接收引用的企微文件 %s 到会话 %s", f["path"], session_key)
    return f"（用户引用了文件 {f['name']}，已存为 {f['path']}，可以直接读取）"


async def handle_image_message(
    pipeline: Any,
    frame: dict[str, Any],
    download: Downloader = download_media,
    on_progress: Any = None,
) -> Any:
    """
    企微图片消息和图文混排消息：取出文字和图片，交给 pipeline.handle。
    返回 pipeline 的 Reply，或者一段直接回复给用户的话（str）。
    """
    body = frame.get("body") or {}
    parsed = parse_message(body)

    auth = await pipeline.authorize(frame)
    if isinstance(auth, str):
        return auth
    _, session_key = auth

    # 引用的文件：先存进会话目录，模型在清单里就能看到，也能直接读
    quote_notes = list(parsed.quote_notes)
    for url, aeskey in parsed.quote_files:
        quote_notes.append(await _save_quoted_file(pipeline, session_key, url, aeskey, download))

    items = parsed.items
    text = "\n".join(parsed.texts)
    if quote_notes:
        # 引用的内容是用户消息的一部分，放在用户自己写的话前面，说明是引用来的
        text = "\n".join([*quote_notes, text]) if text else "\n".join(quote_notes)
    if items and not pipeline.config.llm.vision:
        if not text:
            return TEXT_NO_VISION
        # 有文字就照常回答文字部分，并告诉模型用户附了图但看不到
        text = f"{text}\n\n（消息里还带了 {len(items)} 张图片，但当前模型不支持识图，看不到图片内容）"
        items = []

    images, saved, notes = await collect_images(pipeline, frame, session_key, items, download)
    if items and not images:
        failure = "\n".join(notes) or "图片没有取到，请重新发一次。"
        if not parsed.texts:
            return failure  # 只发了图，没图可看，也没别的可答
        # 用户还写了话（比如引用图片再提问）：照常回答，并让模型知道图没取到，免得它瞎猜图里有什么
        text = f"{text}\n\n（图片没能取到，你看不到：{failure}）"
        notes = []

    # 交给 pipeline：用一个只带文字的消息帧，图片单独传。引用已经并进文字里，不再带 quote
    clean = {k: v for k, v in body.items() if k != "quote"}
    text_frame = {**frame, "body": {**clean, "msgtype": "text", "text": {"content": text}}}
    reply = await pipeline.handle(
        text_frame,
        on_progress=on_progress,
        source="wecom",
        images=images,
        image_paths=saved,
    )
    if notes:
        reply.text = reply.text + "\n\n" + "\n".join(notes)
    return reply


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} 字节"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.1f} MB"
