"""
Excel（.xlsx）：读、写、改。

- 写：字符串一律存成文本（以 = + - @ 开头也只是文字，防公式注入）；公式必须显式写成
  {"formula": "=..."}，且只允许白名单里的函数。
- 读：按工作表、按行分页，带行号；默认读公式算好的值。
- 改：按单元格地址改值、插入/删除行（公式引用会跟着平移）、增删改名工作表。
  全部成功才写回；任何一步失败，文件原样不动。

openpyxl 在函数里才导入，没装库时不会影响框架的其他功能。
"""

from __future__ import annotations

import io
import math
import re
import zipfile
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Any

from botkit.local_tools import (
    DEFAULT_READ_CHARS,
    LocalToolError,
    Workspace,
    _int_arg,
    with_upload_notice,
)
from botkit.office_common import (
    CONTROL_CHARS,
    bool_arg,
    check_office_path,
    commit,
    commit_edit,
    existing_office,
    ops_arg,
    write_flags,
)

# Excel 限制
MAX_SHEETS = 20
MAX_COLS = 100
MAX_CELLS_PER_CALL = 200_000
MAX_CELL_CHARS = 32767  # Excel 单元格上限
MAX_FORMULA_CHARS = 200
MAX_EDIT_OPS = 100
MAX_ROW_SHIFT = 1000
MAX_ROW_INDEX = 1_048_576
READ_MAX_COLS = 50
READ_CELL_CHARS = 200
DEFAULT_READ_ROWS = 100
MAX_READ_ROWS = 500
MAX_START_ROW = 1_000_000

# 公式里允许出现的函数。只有计算和文本处理，没有外部数据、执行命令、超链接、
# 间接引用这类函数
FORMULA_FUNCTIONS = frozenset({
    "SUM", "AVERAGE", "COUNT", "COUNTA", "MIN", "MAX", "MEDIAN", "ABS",
    "ROUND", "ROUNDUP", "ROUNDDOWN", "IF", "AND", "OR", "NOT", "IFERROR",
    "SUMIF", "SUMIFS", "COUNTIF", "COUNTIFS", "AVERAGEIF", "SUMPRODUCT",
    "LEFT", "RIGHT", "MID", "LEN", "UPPER", "LOWER", "TRIM", "CONCATENATE", "TEXT",
    "VLOOKUP", "HLOOKUP", "INDEX", "MATCH",
    "TODAY", "DATE", "YEAR", "MONTH", "DAY",
})
_FORMULA_FORBIDDEN_CHARS = set("[]{}|\\@")
_FUNC_NAME = re.compile(r"([A-Za-z_][A-Za-z0-9_.]*)\s*\(")
_STRING_LITERAL = re.compile(r'"(?:[^"]|"")*"')
_SHEET_FORBIDDEN = set("[]:*?/\\")


# --------------------------------------------------------------------------
# 校验
# --------------------------------------------------------------------------


def check_formula(formula: Any) -> str:
    """校验公式，通过返回原公式，不通过抛 LocalToolError。"""
    if not isinstance(formula, str) or not formula.startswith("="):
        raise LocalToolError('公式必须是以 = 开头的字符串，如 {"formula": "=SUM(B2:B10)"}')
    if len(formula) > MAX_FORMULA_CHARS:
        raise LocalToolError(f"公式太长（最多 {MAX_FORMULA_CHARS} 字符）：{formula[:30]}…")
    if CONTROL_CHARS.search(formula) or "\n" in formula or "\t" in formula:
        raise LocalToolError("公式里不能有控制字符或换行")
    bad = _FORMULA_FORBIDDEN_CHARS & set(formula)
    if bad:
        raise LocalToolError(
            f"公式里不能出现这些字符：{' '.join(sorted(bad))}（外部引用、数组常量等不支持）：{formula}"
        )
    stripped = _STRING_LITERAL.sub('""', formula)
    if '"' in stripped.replace('""', ""):
        raise LocalToolError(f"公式里的引号没有配对：{formula}")
    depth = 0
    for ch in stripped:
        depth += (ch == "(") - (ch == ")")
        if depth < 0:
            break
    if depth != 0:
        raise LocalToolError(f"公式里的括号没有配对：{formula}")
    for m in _FUNC_NAME.finditer(stripped):
        fn = m.group(1).upper()
        if fn not in FORMULA_FUNCTIONS:
            raise LocalToolError(
                f"公式里的函数 {m.group(1)} 不在允许范围内。允许：{', '.join(sorted(FORMULA_FUNCTIONS))}"
            )
    return formula


def _check_sheet_name(name: Any, seen: set[str]) -> str:
    if not isinstance(name, str) or not name.strip():
        raise LocalToolError("每个工作表都要有 name（非空字符串）")
    name = name.strip()
    if len(name) > 31:
        raise LocalToolError(f"工作表名最长 31 个字符：{name[:20]}…")
    if _SHEET_FORBIDDEN & set(name) or CONTROL_CHARS.search(name):
        raise LocalToolError(f"工作表名不能含 [ ] : * ? / \\ 等字符：{name}")
    if name.startswith("'") or name.endswith("'"):
        raise LocalToolError(f"工作表名不能以单引号开头或结尾：{name}")
    if name.lower() == "history":
        raise LocalToolError("工作表名不能叫 History（Excel 保留）")
    if name.lower() in seen:
        raise LocalToolError(f"工作表名重复：{name}")
    seen.add(name.lower())
    return name


def _norm_cell(value: Any) -> Any:
    """校验并规范化一个单元格的值。返回 ("s", str) / ("f", str) / ("v", 值) / None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return ("v", value)
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise LocalToolError("单元格里的数字不能是 NaN 或无穷")
        if isinstance(value, int) and abs(value) > 10**15:
            # Excel 只有约 15 位有效数字，更长的整数会失真，当文本存
            return ("s", str(value))
        return ("v", value)
    if isinstance(value, str):
        if len(value) > MAX_CELL_CHARS:
            raise LocalToolError(f"单元格文字太长（最多 {MAX_CELL_CHARS} 字符）")
        return ("s", CONTROL_CHARS.sub("", value))
    if isinstance(value, dict):
        if set(value) != {"formula"}:
            raise LocalToolError('单元格如果是对象，只能是 {"formula": "=..."}')
        return ("f", check_formula(value["formula"]))
    raise LocalToolError(
        f"单元格只能是字符串、数字、布尔、null，或 {{\"formula\": \"=...\"}}，收到 {type(value).__name__}"
    )


def _validate_rows(name: str, rows: Any, budget: list[int]) -> list[list[Any]]:
    if not isinstance(rows, list):
        raise LocalToolError(f"工作表 {name} 的 rows 必须是数组（每行一个数组）")
    out: list[list[Any]] = []
    for r in rows:
        if not isinstance(r, list):
            raise LocalToolError(f"工作表 {name} 的 rows 里每一行都必须是数组")
        if len(r) > MAX_COLS:
            raise LocalToolError(f"一行最多 {MAX_COLS} 列")
        budget[0] += len(r)
        if budget[0] > MAX_CELLS_PER_CALL:
            raise LocalToolError(f"一次调用最多 {MAX_CELLS_PER_CALL} 个单元格，请分多次")
        out.append([_norm_cell(c) for c in r])
    return out


def _validate_sheet_spec(sh: Any, seen: set[str], budget: list[int]) -> dict[str, Any]:
    if not isinstance(sh, dict):
        raise LocalToolError("工作表必须是对象：{name, header, rows}")
    name = _check_sheet_name(sh.get("name"), seen)
    header = sh.get("header")
    if header is not None:
        if not isinstance(header, list):
            raise LocalToolError(f"工作表 {name} 的 header 必须是数组")
        if len(header) > MAX_COLS:
            raise LocalToolError(f"表头最多 {MAX_COLS} 列")
        header = [_norm_cell(h) for h in header]
        if any(h and h[0] == "f" for h in header):
            raise LocalToolError("表头不能是公式")
    rows = _validate_rows(name, sh.get("rows", []), budget)
    if header is None and not rows:
        raise LocalToolError(f"工作表 {name} 没有内容")
    return {"name": name, "header": header, "rows": rows}


def _validate_sheets(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise LocalToolError("sheets 必须是非空数组")
    if len(raw) > MAX_SHEETS:
        raise LocalToolError(f"一次最多 {MAX_SHEETS} 个工作表")
    seen: set[str] = set()
    budget = [0]
    return [_validate_sheet_spec(sh, seen, budget) for sh in raw]


# --------------------------------------------------------------------------
# 风险：编辑会丢东西的工作簿
# --------------------------------------------------------------------------

_RISK_PARTS = (
    ("xl/activex", "ActiveX 控件"),
    ("xl/ctrlprops", "表单控件"),
    ("xl/slicers", "切片器"),
    ("xl/timelines", "时间线"),
    ("xl/embeddings", "嵌入的对象"),
)


def xlsx_risks(path: Path) -> list[str]:
    """
    读到的 openpyxl 保存后会丢的内容：形状和文本框、各类控件、切片器、嵌入对象，
    以及没装 Pillow 时的图片。图表和 openpyxl 能读的图片会保留（图表的细节样式可能有损失）。
    """
    risks: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            names = [i.filename for i in zf.infolist()]
            lower = [n.lower() for n in names]
            for prefix, label in _RISK_PARTS:
                if any(n.startswith(prefix) for n in lower):
                    risks.append(label)
            for n in names:
                if re.match(r"xl/drawings/drawing\d+\.xml$", n):
                    xml = zf.read(n)
                    if re.search(rb"<(\w+:)?(sp|grpSp|cxnSp)[ >]", xml):
                        risks.append("形状或文本框")
                        break
            if any(n.startswith("xl/media/") for n in lower):
                try:
                    import PIL  # noqa: F401
                except ImportError:
                    risks.append("图片（没装 Pillow，保存时会丢）")
    except zipfile.BadZipFile:
        pass
    return risks


def _refuse_if_risky(ws: Workspace, target: Path, args: dict[str, Any], save_as_ok: bool) -> list[str]:
    risks = xlsx_risks(target)
    if risks and not (save_as_ok and args.get("save_as") is not None):
        hint = (
            "请用 save_as 另存为新文件（原文件不动，新文件里这些内容会丢失）"
            if save_as_ok
            else "请用 edit_xlsx 加 save_as 另存为新文件（原文件不动，新文件里这些内容会丢失）"
        )
        raise LocalToolError(
            f"{ws.display(target)} 含有 {'、'.join(sorted(set(risks)))}，直接修改会丢掉它们。{hint}"
        )
    return risks


# --------------------------------------------------------------------------
# 写
# --------------------------------------------------------------------------


def _put(sheet: Any, row: int, col: int, norm: Any) -> None:
    cell = sheet.cell(row=row, column=col)
    if norm is None:
        return
    kind, val = norm
    if kind == "s":
        # 先赋值再强制成文本类型：以 = + - @ 开头的字符串也只是文字，不会被当公式
        cell.value = val
        cell.data_type = "s"
    else:
        cell.value = val


def _display_width(text: str) -> int:
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in text)


def _norm_text(norm: Any) -> str:
    if norm is None:
        return ""
    kind, val = norm
    return "" if kind == "f" else str(val)


def _create_sheet(wb: Any, sh: dict[str, Any]) -> Any:
    """新建一个工作表：表头加粗并冻结首行，列宽按内容估算，加筛选。"""
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    if len(wb.sheetnames) >= MAX_SHEETS:
        raise LocalToolError(f"工作簿最多 {MAX_SHEETS} 个工作表")
    sheet = wb.create_sheet(sh["name"])
    start = 1
    if sh["header"] is not None:
        for ci, h in enumerate(sh["header"], 1):
            _put(sheet, 1, ci, h)
            c = sheet.cell(row=1, column=ci)
            c.font = Font(bold=True)
            c.fill = PatternFill("solid", fgColor="D9E2F3")
            c.alignment = Alignment(vertical="center")
        sheet.freeze_panes = "A2"
        start = 2
    for ri, row in enumerate(sh["rows"], start):
        for ci, norm in enumerate(row, 1):
            _put(sheet, ri, ci, norm)
    # 列宽按内容估算（中文按两个字符宽），限制在 8 到 60 之间
    widths: dict[int, int] = {}
    sample = ([sh["header"]] if sh["header"] is not None else []) + sh["rows"][:200]
    for row in sample:
        for ci, norm in enumerate(row, 1):
            widths[ci] = max(widths.get(ci, 0), _display_width(_norm_text(norm)))
    for ci, w in widths.items():
        sheet.column_dimensions[get_column_letter(ci)].width = max(8, min(w + 2, 60))
    if sh["header"] is not None and sheet.max_row >= 1:
        sheet.auto_filter.ref = sheet.dimensions
    return sheet


def write_xlsx(ws: Workspace, args: dict[str, Any]) -> str:
    from openpyxl import Workbook, load_workbook

    target, _overwrite, append, description = write_flags(ws, args, ".xlsx")
    sheets = _validate_sheets(args.get("sheets"))

    appending = append and target.exists()
    notes: list[str] = []
    if appending:
        check_office_path(target, ".xlsx")
        _refuse_if_risky(ws, target, args, save_as_ok=False)
        try:
            wb = load_workbook(str(target), keep_links=False)
        except Exception:
            raise LocalToolError(f"{ws.display(target)} 不是有效的 xlsx，没法追加") from None
    else:
        wb = Workbook()
        wb.remove(wb.active)

    summary: list[str] = []
    for sh in sheets:
        existing = None
        if appending:
            for title in wb.sheetnames:
                if title.lower() == sh["name"].lower():
                    existing = wb[title]
                    break
        if existing is not None:
            sheet = existing
            start = (sheet.max_row or 0) + 1 if sheet.max_row > 1 or sheet["A1"].value is not None else 1
            if sh["header"] is not None:
                notes.append(f"工作表 {sheet.title} 已存在，header 被忽略")
            for ri, row in enumerate(sh["rows"], start):
                for ci, norm in enumerate(row, 1):
                    _put(sheet, ri, ci, norm)
        else:
            sheet = _create_sheet(wb, sh)
        summary.append(f"{sheet.title}（{len(sh['rows'])} 行数据）")

    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()
    commit(ws, target, data, description)
    verb = "已追加到" if appending else "已写入"
    msg = f"{verb} {ws.display(target)}（{len(data)} 字节）：{'、'.join(summary)}"
    if notes:
        msg += "。注意：" + "；".join(notes)
    return msg


# --------------------------------------------------------------------------
# 读
# --------------------------------------------------------------------------


def _fmt_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        if value.time() == dtime(0, 0):
            return value.date().isoformat()
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, (date, dtime)):
        return value.isoformat()
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        return repr(value)
    text = " ".join(str(value).split())  # 换行压成空格，保证一行一条记录
    text = text.replace("|", "\\|")
    if len(text) > READ_CELL_CHARS:
        text = text[:READ_CELL_CHARS] + "…"
    return text


def read_xlsx(ws: Workspace, args: dict[str, Any]) -> str:
    from openpyxl import load_workbook

    target = existing_office(ws, args, ".xlsx")
    start_row = _int_arg(args, "start_row", 1, low=1, high=MAX_START_ROW)
    max_rows = _int_arg(args, "max_rows", DEFAULT_READ_ROWS, low=1, high=MAX_READ_ROWS)
    sheet_arg = args.get("sheet")
    if sheet_arg is not None and not isinstance(sheet_arg, str):
        raise LocalToolError("sheet 必须是工作表名（字符串）")
    show_formulas = args.get("formulas", False)
    if not isinstance(show_formulas, bool):
        raise LocalToolError("formulas 必须是布尔值")

    try:
        wb = load_workbook(
            str(target), read_only=True, data_only=not show_formulas, keep_links=False
        )
    except Exception:
        raise LocalToolError(f"{ws.display(target)} 打不开，可能已损坏") from None
    try:
        names = wb.sheetnames
        if not names:
            return "（工作簿里没有工作表）"
        listing = []
        for title in names:
            sh = wb[title]
            try:
                rows, cols = sh.max_row, sh.max_column
            except Exception:
                rows = cols = None
            listing.append(f"{title}（约 {rows} 行 × {cols} 列）" if rows and cols else title)
        head = f"[工作簿共 {len(names)} 个工作表：{'、'.join(listing)}]"

        if sheet_arg is None:
            title = names[0]
        else:
            matches = [n for n in names if n.lower() == sheet_arg.strip().lower()]
            if not matches:
                raise LocalToolError(f"没有叫 {sheet_arg} 的工作表。现有：{'、'.join(names)}")
            title = matches[0]
        sheet = wb[title]

        budget = max(500, ws.max_read_chars - 400)
        lines: list[str] = []
        used = 0
        shown_last = start_row - 1
        more = False
        cut_by_chars = False
        wide = False
        for idx, row in enumerate(
            sheet.iter_rows(
                min_row=start_row, max_row=start_row + max_rows, values_only=True
            ),
            start_row,
        ):
            if idx >= start_row + max_rows:
                more = True  # 多读的这一行只是用来判断后面还有没有
                break
            cells = list(row)
            if len(cells) > READ_MAX_COLS:
                wide = True
                cells = cells[:READ_MAX_COLS]
            while cells and cells[-1] is None:
                cells.pop()
            if not cells:
                shown_last = idx
                continue
            line = f"{idx} | " + " | ".join(_fmt_cell(c) for c in cells)
            if used + len(line) + 1 > budget and lines:
                more = True
                cut_by_chars = True
                break
            lines.append(line)
            used += len(line) + 1
            shown_last = idx
        if not lines and not more:
            body = "（这个范围内没有数据）"
        else:
            body = "\n".join(lines)
        info = f"[工作表「{title}」，第 {start_row}–{shown_last} 行；每行开头是行号，单元格用 | 分隔"
        if not show_formulas:
            info += "；公式显示的是上次保存时算出的值，程序刚生成的文件可能为空"
        info += "]"
        if wide:
            info += f"\n[列数超过 {READ_MAX_COLS}，只显示前 {READ_MAX_COLS} 列]"
        if more:
            tail = f"\n[还有更多行，用 start_row={shown_last + 1} 继续读" + (
                "（本次因内容较长提前停下）]" if cut_by_chars else "]"
            )
        else:
            tail = "\n[已读到工作表末尾]"
        out = f"{head}\n{info}\n{body}{tail}"
    finally:
        wb.close()
    return with_upload_notice(ws, target, out)


# --------------------------------------------------------------------------
# 改：edit_xlsx
# --------------------------------------------------------------------------

_REF = re.compile(r"^(\$?)([A-Za-z]{1,3})(\$?)(\d+)$")


def _get_sheet(wb: Any, name: Any) -> Any:
    if not isinstance(name, str) or not name.strip():
        raise LocalToolError("sheet 必须是工作表名")
    for title in wb.sheetnames:
        if title.lower() == name.strip().lower():
            return wb[title]
    raise LocalToolError(f"没有叫 {name} 的工作表。现有：{'、'.join(wb.sheetnames)}")


def _parse_cell(addr: Any) -> tuple[int, int]:
    """A1 地址 -> (行, 列)，都从 1 数。"""
    from openpyxl.utils.cell import column_index_from_string

    if not isinstance(addr, str):
        raise LocalToolError("单元格地址必须是字符串，如 B3")
    m = _REF.match(addr.strip())
    if not m:
        raise LocalToolError(f"单元格地址不合法：{addr}（应像 B3）")
    try:
        col = column_index_from_string(m.group(2).upper())
    except ValueError:
        raise LocalToolError(f"单元格地址不合法：{addr}") from None
    row = int(m.group(4))
    if not 1 <= row <= MAX_ROW_INDEX or col > 16384:
        raise LocalToolError(f"单元格地址超出范围：{addr}")
    return row, col


def _assign(sheet: Any, row: int, col: int, norm: Any) -> None:
    """写一个单元格；norm 为 None 表示清空。"""
    try:
        if norm is None:
            sheet.cell(row=row, column=col).value = None
        else:
            _put(sheet, row, col, norm)
    except AttributeError:
        raise LocalToolError(
            f"{sheet.title}!{sheet.cell(row=row, column=col).coordinate} 属于合并单元格的一部分，只能改合并区域左上角那一格"
        ) from None


def _all_formulas(wb: Any):
    for sheet in wb.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f" and isinstance(cell.value, str):
                    yield sheet, cell


def _shift_formula(
    formula: str, home: str, target: str, at: int, count: int, insert: bool
) -> str:
    """
    把公式里指向 target 工作表的行引用按插入/删除平移。home 是公式所在的工作表。
    删除时，引用落在被删行范围内的抛 LocalToolError（那样会变成 #REF!）。
    """
    from openpyxl.formula import Tokenizer

    tok = Tokenizer(formula)
    changed = False
    for t in tok.items:
        if t.type != "OPERAND" or t.subtype != "RANGE":
            continue
        value = t.value
        sheet_name = home
        ref = value
        if "!" in value:
            prefix, ref = value.rsplit("!", 1)
            sheet_name = prefix.strip("'").replace("''", "'")
        if sheet_name.lower() != target.lower():
            continue
        parts = ref.split(":")
        if not all(_REF.match(p) for p in parts):
            continue  # 整列、命名区域等，行号不受影响
        new_parts = []
        for p in parts:
            m = _REF.match(p)
            row = int(m.group(4))
            if insert:
                if row >= at:
                    row += count
            else:
                end = at + count - 1
                if at <= row <= end:
                    # 区间两端都落在被删的行里，或只有一端落在里面：都会破坏引用
                    raise LocalToolError(
                        f"{home} 的公式 {formula} 引用了要删除的第 {at}–{end} 行里的单元格，删除后会变成 #REF!。"
                        "请先改掉这个公式"
                    )
                if row > end:
                    row -= count
            new_parts.append(f"{m.group(1)}{m.group(2)}{m.group(3)}{row}")
        new_ref = ":".join(new_parts)
        if new_ref != ref:
            t.value = value[: len(value) - len(ref)] + new_ref
            changed = True
    return "=" + "".join(t.value for t in tok.items) if changed else formula


def _row_shift_blocker(wb: Any, sheet: Any) -> str | None:
    """插入/删除行时，openpyxl 不会跟着调整的东西。有就拒绝，免得悄悄改坏。"""
    if sheet.merged_cells.ranges:
        return "有合并单元格"
    if len(sheet.conditional_formatting) > 0:
        return "有条件格式"
    if sheet.data_validations and sheet.data_validations.dataValidation:
        return "有数据验证"
    if sheet.tables:
        return "有表格对象（Ctrl+T 建的表）"
    title = sheet.title.lower()
    for dn in wb.defined_names.values():
        if title in (dn.attr_text or "").lower():
            return f"有引用它的名称「{dn.name}」"
    return None


def _op_set(wb: Any, op: dict[str, Any], budget: list[int]) -> str:
    sheet = _get_sheet(wb, op.get("sheet"))
    row, col = _parse_cell(op.get("cell"))
    budget[0] += 1
    _assign(sheet, row, col, _norm_cell(op.get("value")))
    return f"{sheet.title}!{sheet.cell(row=row, column=col).coordinate} 已改"


def _op_set_rows(wb: Any, op: dict[str, Any], budget: list[int]) -> str:
    sheet = _get_sheet(wb, op.get("sheet"))
    row0, col0 = _parse_cell(op.get("start_cell"))
    rows = _validate_rows(sheet.title, op.get("rows"), budget)
    if not rows:
        raise LocalToolError("rows 是空的")
    for ri, r in enumerate(rows):
        for ci, norm in enumerate(r):
            if row0 + ri > MAX_ROW_INDEX or col0 + ci > 16384:
                raise LocalToolError("写入范围超出工作表边界")
            _assign(sheet, row0 + ri, col0 + ci, norm)
    cells = sum(len(r) for r in rows)
    return f"{sheet.title} 从 {op.get('start_cell')} 起写入 {len(rows)} 行（{cells} 格）"


def _op_shift_rows(wb: Any, op: dict[str, Any], budget: list[int], insert: bool) -> str:
    sheet = _get_sheet(wb, op.get("sheet"))
    at = op.get("at")
    count = op.get("count", 1)
    for key, v in (("at", at), ("count", count)):
        if isinstance(v, bool) or not isinstance(v, int) or v < 1:
            raise LocalToolError(f"{key} 必须是从 1 开始的整数")
    if count > MAX_ROW_SHIFT:
        raise LocalToolError(f"一次最多处理 {MAX_ROW_SHIFT} 行")
    blocker = _row_shift_blocker(wb, sheet)
    if blocker:
        raise LocalToolError(
            f"工作表 {sheet.title} {blocker}，插入或删除行不会同步调整它们。请在 Excel 里手动操作，或改用 set / set_rows"
        )
    # 先把全工作簿的公式引用算好（删除时可能抛错），再动单元格
    updates = []
    for fsheet, cell in _all_formulas(wb):
        new = _shift_formula(cell.value, fsheet.title, sheet.title, at, count, insert)
        if new != cell.value:
            updates.append((cell, new))
    if insert:
        sheet.insert_rows(at, count)
    else:
        sheet.delete_rows(at, count)
    for cell, new in updates:
        cell.value = new
    if sheet.auto_filter.ref:
        sheet.auto_filter.ref = sheet.dimensions
    verb = "插入" if insert else "删除"
    extra = f"，{len(updates)} 个公式的引用已同步调整" if updates else ""
    return f"{sheet.title} 在第 {at} 行{'前' if insert else '起'}{verb} {count} 行{extra}"


def _op_add_sheet(wb: Any, op: dict[str, Any], budget: list[int]) -> str:
    seen = {n.lower() for n in wb.sheetnames}
    spec = _validate_sheet_spec(op, seen, budget)
    sheet = _create_sheet(wb, spec)
    return f"新建工作表 {sheet.title}（{len(spec['rows'])} 行数据）"


def _formula_mentions(wb: Any, name: str) -> bool:
    needle = name.lower()
    for _s, cell in _all_formulas(wb):
        v = cell.value.lower()
        if f"{needle}!" in v or f"'{needle}'!" in v:
            return True
    return False


def _op_rename_sheet(wb: Any, op: dict[str, Any], budget: list[int]) -> str:
    sheet = _get_sheet(wb, op.get("sheet"))
    seen = {n.lower() for n in wb.sheetnames if n != sheet.title}
    new = _check_sheet_name(op.get("new_name"), seen)
    if _formula_mentions(wb, sheet.title):
        raise LocalToolError(
            f"有公式引用工作表 {sheet.title}，改名后这些公式会失效。请先改掉这些公式"
        )
    old = sheet.title
    sheet.title = new
    return f"工作表 {old} 改名为 {new}"


def _op_delete_sheet(wb: Any, op: dict[str, Any], budget: list[int]) -> str:
    sheet = _get_sheet(wb, op.get("sheet"))
    if len(wb.sheetnames) == 1:
        raise LocalToolError("不能删掉最后一个工作表")
    if _formula_mentions(wb, sheet.title):
        raise LocalToolError(f"有公式引用工作表 {sheet.title}，删除后这些公式会失效。请先改掉这些公式")
    title = sheet.title
    wb.remove(sheet)
    return f"删除工作表 {title}"


_XLSX_OPS = {
    "set": _op_set,
    "set_rows": _op_set_rows,
    "insert_rows": lambda wb, op, b: _op_shift_rows(wb, op, b, True),
    "delete_rows": lambda wb, op, b: _op_shift_rows(wb, op, b, False),
    "add_sheet": _op_add_sheet,
    "rename_sheet": _op_rename_sheet,
    "delete_sheet": _op_delete_sheet,
}


def edit_xlsx(ws: Workspace, args: dict[str, Any]) -> str:
    from openpyxl import load_workbook

    target = existing_office(ws, args, ".xlsx")
    ops = ops_arg(args, MAX_EDIT_OPS)
    risks = _refuse_if_risky(ws, target, args, save_as_ok=True)
    try:
        wb = load_workbook(str(target), keep_links=False)
    except Exception:
        raise LocalToolError(f"{ws.display(target)} 打不开，可能已损坏") from None

    budget = [0]
    done: list[str] = []
    for i, op in enumerate(ops, 1):
        fn = _XLSX_OPS.get(op["op"])
        if fn is None:
            raise LocalToolError(
                f"第 {i} 个操作的 op「{op['op']}」不认识。可用：{'、'.join(_XLSX_OPS)}。文件没有被修改"
            )
        try:
            done.append(f"{i}. {fn(wb, op, budget)}")
        except LocalToolError as e:
            raise LocalToolError(f"第 {i} 个操作（{op['op']}）失败：{e}。文件没有被修改") from None
    buf = io.BytesIO()
    wb.save(buf)
    out = commit_edit(ws, target, args, ".xlsx", buf.getvalue())
    if out == target:
        head = f"已修改 {ws.display(target)}："
    else:
        head = f"已另存为 {ws.display(out)}（原文件 {ws.display(target)} 没动）："
    msg = head + "\n" + "\n".join(done)
    if risks:
        msg += f"\n注意：原文件里的 {'、'.join(sorted(set(risks)))} 没有带到新文件里"
    return msg
