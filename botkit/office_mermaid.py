"""
把 Mermaid 图渲染成 PNG，供 write_docx / edit_docx 插进 Word，也可以用 render_mermaid 工具单独出图。

渲染靠 mermaid-cli（命令 mmdc，需要 Node.js 和一个 Chrome/Edge 浏览器），框架本身不带。
最省事的装法是一条命令，装到用户目录下，不动系统的全局环境：

    python -m botkit setup-mermaid

找 mmdc 的顺序：环境变量 BOTKIT_MMDC（完整路径）、PATH 里的 mmdc、setup-mermaid 装的位置
（~/.botkit/mermaid，可用环境变量 BOTKIT_HOME 改掉 ~/.botkit）。
浏览器的顺序：环境变量 PUPPETEER_EXECUTABLE_PATH、本机常见位置的 Chrome / Edge / Chromium。
Linux 容器里以 root 跑浏览器通常要关沙箱，把 {"args": ["--no-sandbox"]} 写进一个 JSON 文件，
用环境变量 BOTKIT_MMDC_PUPPETEER_CONFIG 指给框架。

安全：
- Mermaid 源码走临时文件，命令行参数里没有任何模型生成的内容，不经过 shell。
- 用 securityLevel=strict（不允许点击事件和任意 HTML），图里用 %%{init}%% 也改不掉这一项。
- 有超时、源码长度、输出体积和图片尺寸上限，同时最多跑 2 个渲染。
- 渲染失败（语法错、没装渲染器）整次写入都拒绝，错误原文交给模型，让它改正语法。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from botkit.local_tools import LocalToolError, Workspace
from botkit.office_common import bool_arg, commit, desc_arg

logger = logging.getLogger(__name__)

MAX_SOURCE_CHARS = 20000
MAX_PNG_BYTES = 3 * 1024 * 1024
MAX_PNG_PIXELS = 8000
RENDER_TIMEOUT_SECONDS = 45
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_slots = threading.Semaphore(2)

INSTALL_HINT = (
    "没有找到 mermaid 渲染器。在服务器上运行 `python -m botkit setup-mermaid` 安装"
    "（需要 Node.js 和 Chrome 或 Edge），装好后重启 Agent。"
    "暂时不装的话，不要用字符画代替，把 mermaid 源码放进 ```text 代码块，并告诉用户这台服务器还不能出图"
)


# --------------------------------------------------------------------------
# 找命令和浏览器
# --------------------------------------------------------------------------


def botkit_home() -> Path:
    env = os.environ.get("BOTKIT_HOME", "").strip()
    return Path(env).expanduser() if env else Path.home() / ".botkit"


def install_dir() -> Path:
    return botkit_home() / "mermaid"


def _local_mmdc() -> str | None:
    bin_dir = install_dir() / "node_modules" / ".bin"
    for name in ("mmdc.cmd", "mmdc"):
        p = bin_dir / name
        if p.is_file():
            return str(p)
    return None


def find_mmdc() -> str | None:
    explicit = os.environ.get("BOTKIT_MMDC", "").strip()
    if explicit:
        return explicit if Path(explicit).is_file() else None
    return shutil.which("mmdc") or _local_mmdc()


def find_browser() -> str | None:
    """本机的 Chrome / Edge / Chromium。环境变量 PUPPETEER_EXECUTABLE_PATH 优先。"""
    env = os.environ.get("PUPPETEER_EXECUTABLE_PATH", "").strip()
    if env:
        return env if Path(env).is_file() else None
    candidates: list[str] = []
    if os.name == "nt":
        for var in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
            base = os.environ.get(var)
            if not base:
                continue
            candidates += [
                rf"{base}\Google\Chrome\Application\chrome.exe",
                rf"{base}\Microsoft\Edge\Application\msedge.exe",
            ]
    else:
        candidates += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    for c in candidates:
        if Path(c).is_file():
            return c
    return None


def available() -> bool:
    return find_mmdc() is not None


def png_size(data: bytes) -> tuple[int, int]:
    """读 PNG 头里的宽高（像素）。不是 PNG 抛 LocalToolError。"""
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise LocalToolError("渲染结果不是有效的 PNG 图片")
    return struct.unpack(">II", data[16:24])


# --------------------------------------------------------------------------
# 渲染
# --------------------------------------------------------------------------


def render_mermaid(source: str) -> bytes:
    """渲染一段 Mermaid 源码，返回 PNG 字节。失败抛 LocalToolError（消息交给模型看）。"""
    source = _CONTROL.sub("", source).strip()
    if not source:
        raise LocalToolError("mermaid 图的内容是空的")
    if len(source) > MAX_SOURCE_CHARS:
        raise LocalToolError(f"mermaid 源码太长（最多 {MAX_SOURCE_CHARS} 字符），请拆成几张图")
    mmdc = find_mmdc()
    if mmdc is None:
        raise LocalToolError(INSTALL_HINT)

    with tempfile.TemporaryDirectory(prefix="botkit-mmd-") as tmp:
        tmpdir = Path(tmp)
        src, out, conf = tmpdir / "in.mmd", tmpdir / "out.png", tmpdir / "mermaid.json"
        src.write_text(source, encoding="utf-8")
        conf.write_text(
            json.dumps({
                "theme": "default",
                "securityLevel": "strict",
                "fontFamily": "Microsoft YaHei, PingFang SC, Noto Sans CJK SC, SimHei, sans-serif",
            }),
            encoding="utf-8",
        )
        # 只用各版本 mmdc 都认的参数（新版去掉了 -w，-s 是缩放倍数）
        cmd = [mmdc, "-i", str(src), "-o", str(out), "-c", str(conf),
               "-b", "white", "-s", "2", "-q"]
        pconf = os.environ.get("BOTKIT_MMDC_PUPPETEER_CONFIG", "").strip()
        if pconf and Path(pconf).is_file():
            cmd += ["-p", pconf]
        else:
            browser = find_browser()
            if browser:
                # 用本机浏览器时走新版无头模式：新版 Chrome 的完整程序已经不支持旧的 shell 模式
                pfile = tmpdir / "puppeteer.json"
                pfile.write_text(
                    json.dumps({"executablePath": browser, "headless": True}), encoding="utf-8"
                )
                cmd += ["-p", str(pfile)]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with _slots:
            try:
                proc = subprocess.run(
                    cmd, cwd=tmp, capture_output=True, timeout=RENDER_TIMEOUT_SECONDS,
                    creationflags=flags,
                )
            except subprocess.TimeoutExpired:
                raise LocalToolError(
                    f"mermaid 渲染超时（{RENDER_TIMEOUT_SECONDS} 秒），图可能太复杂，请简化或拆开"
                ) from None
            except OSError as e:
                raise LocalToolError(f"没能启动 mermaid 渲染器：{e}") from None
        if proc.returncode != 0 or not out.is_file():
            err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()
            # 只留一段：puppeteer 的栈很长，真正的原因在前几行
            err = " ".join(err.split())[:600]
            raise LocalToolError(f"mermaid 渲染失败，请检查语法：{err or '没有错误信息'}")
        data = out.read_bytes()
    if len(data) > MAX_PNG_BYTES:
        raise LocalToolError("渲染出的图片太大，请简化这张图")
    w, h = png_size(data)
    if w > MAX_PNG_PIXELS or h > MAX_PNG_PIXELS:
        raise LocalToolError(f"渲染出的图片尺寸过大（{w}×{h} 像素），请简化或拆开")
    return data


def cache_key(source: str) -> str:
    return hashlib.sha256(source.strip().encode("utf-8")).hexdigest()


def render_to_file(ws: Workspace, args: dict[str, Any]) -> str:
    """render_mermaid 工具：把 mermaid 源码渲染成 PNG 存进工作目录，之后可以在 Word 里引用。"""
    target = ws.resolve(args.get("path"), suffixes=(".png",))
    source = args.get("source")
    if not isinstance(source, str):
        raise LocalToolError("source 必须是字符串（mermaid 源码）")
    overwrite = bool_arg(args, "overwrite")
    description = desc_arg(args)
    if target.exists() and not target.is_file():
        raise LocalToolError(f"{ws.display(target)} 不是普通文件")
    if target.exists() and not overwrite:
        raise LocalToolError(
            f"文件 {ws.display(target)} 已存在。要覆盖请传 overwrite=true，或换个文件名"
        )
    data = render_mermaid(source)
    commit(ws, target, data, description)
    w, h = png_size(data)
    rel = ws.display(target)
    return (
        f"已生成 {rel}（{w}×{h} 像素，{len(data)} 字节）。"
        f"要放进 Word，在 write_docx / edit_docx 的 Markdown 里单独一行写 ![图注]({rel})"
    )


# --------------------------------------------------------------------------
# 安装：python -m botkit setup-mermaid
# --------------------------------------------------------------------------


def setup(log=print) -> int:
    """
    把 mermaid-cli 装到 ~/.botkit/mermaid（不动全局环境），再渲染一张小图确认能用。
    返回进程退出码：0 成功，1 失败。
    """
    npm = shutil.which("npm")
    if npm is None:
        log("没有找到 npm。mermaid 渲染需要 Node.js，请先安装：https://nodejs.org/")
        return 1
    browser = find_browser()
    env = os.environ.copy()
    if browser:
        log(f"找到本机浏览器：{browser}（不再另外下载浏览器）")
        env["PUPPETEER_SKIP_DOWNLOAD"] = "1"
    else:
        log(
            "没有找到 Chrome 或 Edge。请先安装其中一个，或设置环境变量 PUPPETEER_EXECUTABLE_PATH 指向它。"
            "继续安装的话，mermaid-cli 会尝试自带下载一个浏览器（约 150MB，需要能上网）。"
        )
    target = install_dir()
    target.mkdir(parents=True, exist_ok=True)
    log(f"安装位置：{target}")
    log("正在安装 @mermaid-js/mermaid-cli，首次约几分钟……")
    try:
        proc = subprocess.run(
            [npm, "install", "--prefix", str(target), "@mermaid-js/mermaid-cli",
             "--no-audit", "--no-fund"],
            env=env, timeout=1800,
        )
    except subprocess.TimeoutExpired:
        log("安装超时（30 分钟），请检查网络后重试")
        return 1
    except OSError as e:
        log(f"没能运行 npm：{e}")
        return 1
    if proc.returncode != 0:
        log(f"npm 安装失败（退出码 {proc.returncode}），请看上面的错误信息。常见原因是网络或代理，可以先配置 npm 的镜像或代理")
        return 1
    log("安装完成，正在渲染一张小图确认能用……")
    try:
        data = render_mermaid("flowchart LR\n  A[开始] --> B[结束]")
    except LocalToolError as e:
        log(f"安装好了，但渲染测试失败：{e}")
        if not browser:
            log("多半是没有可用的浏览器，请安装 Chrome 或 Edge 后再试。")
        return 1
    w, h = png_size(data)
    log(f"渲染成功（{w}×{h} 像素）。重启 Agent 后，write_docx / edit_docx / render_mermaid 就能画 mermaid 图了。")
    return 0
