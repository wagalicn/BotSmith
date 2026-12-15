"""
产出物下载链接：签名、校验、拼 URL。

链接形如 {base}/artifacts/{会话目录}/{文件相对路径}?exp=<到期时间戳>&sig=<签名>。
签名就是凭证，点链接直接下载，不用再带 Bearer token（Dify、门户、浏览器都能直接用）。

- 签名覆盖（会话目录、文件路径、到期时间），改任何一项都会验不过。
- 签名密钥从 api.token 派生。换 token 会让已发出的链接全部失效，这是预期行为。
- 有效期等于 local_tools.retention_days（默认 7 天），和文件保留期一致。
- 无状态：无法单独撤销某条链接，只能等它过期，或者删文件。
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any
from urllib.parse import quote

from botkit.config import BotConfig

ARTIFACT_ROUTE = "/artifacts"
ARTIFACT_ROUTE_NAME = "botkit-artifact-download"

OK = "ok"
BAD = "bad"
EXPIRED = "expired"


def _key(api_token: str) -> bytes:
    # 不直接拿 token 当密钥：派生一次，避免和别处用 token 的场景串用
    return hmac.new(api_token.encode("utf-8"), b"botkit-artifact-link-v1", hashlib.sha256).digest()


def sign(api_token: str, dir_id: str, rel: str, exp: int) -> str:
    msg = f"{dir_id}\n{rel}\n{exp}".encode("utf-8")
    return hmac.new(_key(api_token), msg, hashlib.sha256).hexdigest()


def verify(
    api_token: str, dir_id: str, rel: str, exp_raw: str, sig: str, now: float | None = None
) -> str:
    """返回 OK / BAD / EXPIRED。先验签名再看过期，伪造的链接不会因此得知过期时间。"""
    if not api_token:
        return BAD
    try:
        exp = int(exp_raw)
    except (TypeError, ValueError):
        return BAD
    expected = sign(api_token, dir_id, rel, exp)
    if not hmac.compare_digest(expected.encode("ascii"), (sig or "").encode("utf-8", "replace")):
        return BAD
    return EXPIRED if (time.time() if now is None else now) > exp else OK


def link_ttl_seconds(config: BotConfig) -> int:
    return config.local_tools.retention_days * 86400


def build_url(
    config: BotConfig, base: str, dir_id: str, rel: str, now: float | None = None
) -> tuple[str, int] | None:
    """拼一条下载链接，返回 (url, 到期时间戳)。没有 api.token 或 base 时返回 None。"""
    token = config.api.token
    if not token or not base:
        return None
    exp = int((time.time() if now is None else now) + link_ttl_seconds(config))
    sig = sign(token, dir_id, rel, exp)
    path = f"{ARTIFACT_ROUTE}/{quote(dir_id, safe='')}/{quote(rel, safe='/')}"
    return f"{base.rstrip('/')}{path}?exp={exp}&sig={sig}", exp


def with_links(
    config: BotConfig, artifacts: list[dict[str, Any]], base: str, now: float | None = None
) -> list[dict[str, Any]]:
    """把本轮产出物（local_artifacts_since 的结果）补上下载链接，整理成对外返回的形状。"""
    out: list[dict[str, Any]] = []
    for a in artifacts:
        item: dict[str, Any] = {
            "name": a["name"],
            "path": a["path"],
            "size": a["size"],
            "description": a.get("description", ""),
        }
        built = build_url(config, base, a["dir"], a["path"], now)
        if built is not None:
            item["url"], item["expires_at"] = built
        out.append(item)
    return out


def links_text(items: list[dict[str, Any]], days: int) -> str:
    """企微等纯文本渠道：回复末尾追加的下载说明。没有带链接的产出物时返回空串。"""
    rows = []
    for it in items:
        if "url" not in it:
            continue
        desc = f"（{it['description']}）" if it.get("description") else ""
        rows.append(f"- {it['name']}{desc}：{it['url']}")
    if not rows:
        return ""
    return f"\n\n产出物下载（{days} 天内有效）：\n" + "\n".join(rows)
