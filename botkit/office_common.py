"""
Word / Excel 工具的公共部分：依赖检查、压缩包安全检查、参数校验、原子提交。
"""

from __future__ import annotations

import importlib.util
import io
import logging
import re
import zipfile
from pathlib import Path
from typing import Any

from botkit.local_tools import (
    MAX_DESCRIPTION_CHARS,
    LocalToolError,
    Workspace,
    _atomic_write,
    _one_line,
)

logger = logging.getLogger(__name__)

OFFICE_TOOL_NAMES = (
    "read_docx", "write_docx", "edit_docx", "read_xlsx", "write_xlsx", "edit_xlsx",
)

# 压缩包检查的上限。单文件上限默认 5MB，正常文档解压后不会大到哪去；
# 解压后超过这个量几乎一定是压缩炸弹
MAX_ZIP_ENTRIES = 2000
MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024

CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")

_LIB_FOR_TOOL = {
    "read_docx": ("docx", "python-docx"),
    "write_docx": ("docx", "python-docx"),
    "edit_docx": ("docx", "python-docx"),
    "read_xlsx": ("openpyxl", "openpyxl"),
    "write_xlsx": ("openpyxl", "openpyxl"),
    "edit_xlsx": ("openpyxl", "openpyxl"),
}


def require_dependencies(enabled: list[str] | tuple[str, ...]) -> None:
    """启用的工具需要的库没装就抛 ValueError（启动失败），消息里写明怎么装。"""
    missing: dict[str, list[str]] = {}
    for tool in enabled:
        lib = _LIB_FOR_TOOL.get(tool)
        if lib and importlib.util.find_spec(lib[0]) is None:
            missing.setdefault(lib[1], []).append(tool)
    if missing:
        detail = "；".join(f"{'、'.join(tools)} 需要 {pkg}" for pkg, tools in missing.items())
        raise ValueError(
            f"启用了 Word/Excel 工具，但缺少依赖：{detail}。"
            "请安装：pip install 'botsmith[office]'（或 pip install python-docx openpyxl）"
        )


def _check_zip(name: str, zf: zipfile.ZipFile, kind: str) -> None:
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise LocalToolError(f"{name} 内部文件过多（{len(infos)} 个），不处理")
    total = 0
    names = set()
    for info in infos:
        if info.flag_bits & 0x1:
            raise LocalToolError(f"{name} 是加密的，不处理。请去掉密码后再用")
        total += info.file_size
        names.add(info.filename)
    if total > MAX_UNCOMPRESSED_BYTES:
        raise LocalToolError(f"{name} 解压后有 {total} 字节，超过上限，不处理")
    if any(n.lower().endswith("vbaproject.bin") for n in names):
        raise LocalToolError(f"{name} 含有宏（VBA），不处理")
    required = "word/document.xml" if kind == ".docx" else "xl/workbook.xml"
    if required not in names:
        raise LocalToolError(f"{name} 不是有效的 {kind} 文件")


def check_office_bytes(name: str, data: bytes) -> None:
    """上传时检查：必须是真正的 docx/xlsx（看内容，不看扩展名）。失败抛 LocalToolError。"""
    kind = Path(name).suffix.lower()
    if not data.startswith(b"PK\x03\x04"):
        if data.startswith(b"\xd0\xcf\x11\xe0"):
            raise LocalToolError(
                f"{name} 是旧版 Office 格式或加密文件，不支持。请用 Word/Excel 另存为 {kind} 再上传"
            )
        raise LocalToolError(f"{name} 不是有效的 {kind} 文件")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            _check_zip(name, zf, kind)
    except zipfile.BadZipFile:
        raise LocalToolError(f"{name} 不是有效的 {kind} 文件") from None


def check_office_path(target: Path, kind: str) -> None:
    try:
        with zipfile.ZipFile(target) as zf:
            _check_zip(target.name, zf, kind)
    except zipfile.BadZipFile:
        raise LocalToolError(f"{target.name} 不是有效的 {kind} 文件") from None


def existing_office(ws: Workspace, args: dict[str, Any], kind: str) -> Path:
    """读/改工具共用：解析路径、确认存在、大小在上限内、压缩包安全。"""
    target = ws.resolve(args.get("path"), suffixes=(kind,))
    if not target.is_file():
        raise LocalToolError(f"文件 {ws.display(target)} 不存在")
    size = target.stat().st_size
    if size > ws.max_file_bytes:
        raise LocalToolError(
            f"文件 {size} 字节，超过单文件上限 {ws.max_file_bytes} 字节，不读取"
        )
    check_office_path(target, kind)
    return target


def bool_arg(args: dict[str, Any], key: str) -> bool:
    val = args.get(key, False)
    if not isinstance(val, bool):
        raise LocalToolError(f"{key} 必须是布尔值")
    return val


def desc_arg(args: dict[str, Any]) -> str | None:
    description = args.get("description")
    if description is not None and not isinstance(description, str):
        raise LocalToolError("description 必须是字符串")
    return description


def write_flags(
    ws: Workspace, args: dict[str, Any], kind: str
) -> tuple[Path, bool, bool, str | None]:
    """写工具共用：路径、overwrite、append、description 的校验。"""
    target = ws.resolve(args.get("path"), suffixes=(kind,))
    overwrite = bool_arg(args, "overwrite")
    append = bool_arg(args, "append")
    if append and overwrite:
        raise LocalToolError("append 和 overwrite 不能同时为 true")
    description = desc_arg(args)
    if target.exists() and not target.is_file():
        raise LocalToolError(f"{ws.display(target)} 不是普通文件")
    if target.exists() and not append and not overwrite:
        raise LocalToolError(
            f"文件 {ws.display(target)} 已存在。要覆盖请传 overwrite=true，"
            "要接在后面请传 append=true，或换个文件名"
        )
    return target, overwrite, append, description


def commit(ws: Workspace, target: Path, data: bytes, description: str | None) -> None:
    """检查大小和目录总量后原子写入，并登记产出物。"""
    if len(data) > ws.max_file_bytes:
        raise LocalToolError(
            f"生成的文件有 {len(data)} 字节，超过单文件上限 {ws.max_file_bytes} 字节"
        )
    old = target.stat().st_size if target.exists() else 0
    ws.check_quota(len(data) - old)
    _atomic_write(ws, target, data)
    try:
        ws.index.record(
            ws.display(target),
            len(data),
            _one_line(description, MAX_DESCRIPTION_CHARS) if description is not None else None,
        )
    except OSError:
        logger.warning("登记产出物 %s 失败", target, exc_info=True)


def commit_edit(
    ws: Workspace, source: Path, args: dict[str, Any], kind: str, data: bytes
) -> Path:
    """
    编辑工具的提交：没有 save_as 就改原文件，有就另存为新文件（原文件不动）。
    另存时 overwrite=true 才允许覆盖已有文件。返回最终写入的路径。
    """
    save_as = args.get("save_as")
    if save_as is None:
        commit(ws, source, data, None)
        return source
    out = ws.resolve(save_as, suffixes=(kind,))
    if out.exists() and not bool_arg(args, "overwrite"):
        raise LocalToolError(
            f"文件 {ws.display(out)} 已存在。要覆盖请传 overwrite=true，或换个 save_as"
        )
    if out.exists() and not out.is_file():
        raise LocalToolError(f"{ws.display(out)} 不是普通文件")
    commit(ws, out, data, desc_arg(args))
    return out


def ops_arg(args: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    ops = args.get("operations")
    if not isinstance(ops, list) or not ops:
        raise LocalToolError("operations 必须是非空数组，每项是 {\"op\": ..., ...}")
    if len(ops) > limit:
        raise LocalToolError(f"一次最多 {limit} 个操作，请分多次")
    for i, op in enumerate(ops, 1):
        if not isinstance(op, dict) or not isinstance(op.get("op"), str):
            raise LocalToolError(f"第 {i} 个操作必须是对象，且有 op 字段")
    return ops
