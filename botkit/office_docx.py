"""
Word（.docx）：读、写、改。

- 写：模型给 Markdown，转成 Word。支持标题、列表、表格、粗体斜体、行内代码、代码块、引用、
  分隔线、链接、工作区里的图片，以及 ```mermaid 代码块（渲染成图片插入）。
- 读：按文档顺序取出正文，转成 Markdown 风格的文本，保留标题、列表、粗体斜体、链接地址、
  表格（带编号、合并单元格、单元格内多行、嵌套表）、图片位置。页眉页脚、批注、脚注、文本框不读。
- 改：替换文字（跨 run）、按标题插入/替换/删除章节、改表格单元格、加删表格行。
  所有操作先在内存里做，全部成功才写回；任何一步失败，文件原样不动。

python-docx 在函数里才导入，没装库时不会影响框架的其他功能。
"""

from __future__ import annotations

import copy
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from botkit import office_mermaid
from botkit.local_tools import (
    DEFAULT_READ_CHARS,
    LocalToolError,
    Workspace,
    slice_text,
    with_upload_notice,
)
from botkit.office_common import (
    CONTROL_CHARS,
    check_office_path,
    commit,
    commit_edit,
    existing_office,
    ops_arg,
    write_flags,
)

# read_docx 最多从文档里抽多少字符（再多的话后面的内容不读，并在结尾说明）
MAX_EXTRACT_CHARS = 1_000_000
MAX_EDIT_OPS = 100
MAX_IMAGES_PER_CALL = 20
MAX_MERMAID_PER_CALL = 5
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif")
MERMAID_DESCR_PREFIX = "mermaid:\n"
MERMAID_DESCR_MAX = 4000

_BODY_FONT_LATIN = "Calibri"
_BODY_FONT_EAST_ASIA = "微软雅黑"
_CODE_FONT = "Consolas"
_MAX_TABLE_ROWS = 5000
_MONO_FONTS = {"consolas", "courier new", "courier", "menlo", "monaco", "lucida console"}
_NS_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"


# --------------------------------------------------------------------------
# 公共：XML 辅助
# --------------------------------------------------------------------------


def _tag(el: Any) -> str:
    t = el.tag
    return t.rsplit("}", 1)[-1] if isinstance(t, str) else ""


def _blocks(parent: Any):
    """body 或单元格里的块（段落 p、表格 tbl）；穿透内容控件 sdt。"""
    from docx.oxml.ns import qn

    for child in parent.iterchildren():
        t = _tag(child)
        if t in ("p", "tbl"):
            yield t, child
        elif t == "sdt":
            content = child.find(qn("w:sdtContent"))
            if content is not None:
                yield from _blocks(content)


def _heading_level(p_el: Any, doc: Any) -> int | None:
    """标题级别（1–9），不是标题返回 None。看样式名，样式没有再看段落自带的大纲级别。"""
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    try:
        name = Paragraph(p_el, doc).style.name or ""
    except Exception:
        name = ""
    m = re.match(r"^(?:heading|标题)\s*(\d)$", name, re.I)
    if m:
        return int(m.group(1))
    if name.lower() == "title" or name == "标题":
        return 1
    ppr = p_el.find(qn("w:pPr"))
    if ppr is not None:
        lvl = ppr.find(qn("w:outlineLvl"))
        if lvl is not None:
            try:
                n = int(lvl.get(qn("w:val")))
            except (TypeError, ValueError):
                return None
            if 0 <= n <= 8:
                return n + 1
    return None


def _top_tables(doc: Any) -> list[Any]:
    """文档顶层的表格（不含嵌套），按出现顺序。read_docx 里的「[表 N]」编号和它一致。"""
    return [el for kind, el in _blocks(doc.element.body) if kind == "tbl"]


def _display_width(text: str) -> int:
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in text)


# --------------------------------------------------------------------------
# Markdown 解析
# --------------------------------------------------------------------------

_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_HR = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
_LIST = re.compile(r"^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_IMAGE_LINE = re.compile(r"^\s*!\[(?P<alt>[^\]]*)\]\((?P<src>[^)\s]+)\)\s*$")
_BR = re.compile(r"<br\s*/?>", re.I)
_INLINE = re.compile(
    r"\*\*(?P<b>.+?)\*\*"
    r"|`(?P<c>[^`]+)`"
    r"|\[(?P<lt>[^\]]+)\]\((?P<lu>[^)\s]+)\)"
    r"|\*(?P<i>[^*\s](?:[^*]*[^*\s])?)\*"
)


def _split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.replace("\\|", "|").strip() for c in re.split(r"(?<!\\)\|", s)]


def parse_markdown(md: str) -> list[tuple]:
    """
    把 Markdown 切成块：heading / para / li / code / mermaid / image / table / quote / hr。
    只支持常用语法。```mermaid 代码块和单独一行的 ![说明](工作区路径) 是图。
    """
    lines = CONTROL_CHARS.sub("", md).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[tuple] = []
    para: list[str] = []
    stack: list[int] = []  # 列表缩进栈，用来算嵌套层级

    def flush() -> None:
        if para:
            blocks.append(("para", "\n".join(para)))
            para.clear()

    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        fence = _FENCE.match(line)
        if fence:
            flush()
            stack.clear()
            marker = fence.group(1)
            info = line.strip()[len(marker):].strip()
            code: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith(marker):
                code.append(lines[i])
                i += 1
            if info.lower().split(" ", 1)[0] == "mermaid":
                blocks.append(("mermaid", info[7:].strip(), "\n".join(code)))
            else:
                blocks.append(("code", "\n".join(code)))
            i += 1
            continue
        if not line.strip():
            flush()
            i += 1
            continue
        m = _HEADING.match(line)
        if m:
            flush()
            stack.clear()
            blocks.append(("heading", len(m.group(1)), m.group(2).strip()))
            i += 1
            continue
        if _HR.match(line):
            flush()
            stack.clear()
            blocks.append(("hr",))
            i += 1
            continue
        m = _IMAGE_LINE.match(line)
        if m:
            flush()
            stack.clear()
            blocks.append(("image", m.group("alt").strip(), m.group("src")))
            i += 1
            continue
        if (
            "|" in line
            and i + 1 < n
            and "-" in lines[i + 1]
            and _TABLE_SEP.match(lines[i + 1])
            and ("|" in lines[i + 1] or "|" in line.strip()[1:])
        ):
            flush()
            stack.clear()
            rows = [_split_row(line)]
            i += 2
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_row(lines[i]))
                i += 1
            if len(rows) > _MAX_TABLE_ROWS:
                raise LocalToolError(f"表格行数太多（超过 {_MAX_TABLE_ROWS} 行），请拆开或改用 write_xlsx")
            blocks.append(("table", rows))
            continue
        m = _LIST.match(line)
        if m:
            flush()
            indent = len(m.group(1).expandtabs(4))
            while stack and stack[-1] > indent:
                stack.pop()
            if not stack or stack[-1] < indent:
                stack.append(indent)
            marker = m.group(2)
            blocks.append((
                "li", min(len(stack) - 1, 2), marker[0].isdigit(), marker, m.group(3).strip(),
            ))
            i += 1
            continue
        if line.lstrip().startswith(">"):
            flush()
            stack.clear()
            quote: list[str] = []
            while i < n and lines[i].lstrip().startswith(">"):
                quote.append(lines[i].lstrip()[1:].strip())
                i += 1
            blocks.append(("quote", "\n".join(quote)))
            continue
        stack.clear()
        para.append(line.strip())
        i += 1
    flush()
    return blocks


# --------------------------------------------------------------------------
# 写：Markdown -> docx
# --------------------------------------------------------------------------


def _set_fonts(rpr_owner: Any, latin: str | None, east_asia: str) -> None:
    """给样式或 run 设字体：西文字体 + 东亚字体（中文），并去掉会覆盖它们的主题字体属性。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    rpr = rpr_owner.get_or_add_rPr()
    fonts = rpr.find(qn("w:rFonts"))
    if fonts is None:
        fonts = OxmlElement("w:rFonts")
        rpr.insert(0, fonts)
    for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
        if fonts.get(qn(attr)) is not None:
            del fonts.attrib[qn(attr)]
    if latin:
        fonts.set(qn("w:ascii"), latin)
        fonts.set(qn("w:hAnsi"), latin)
    fonts.set(qn("w:eastAsia"), east_asia)


def _new_document() -> Any:
    from docx import Document
    from docx.shared import Cm

    doc = Document()
    for sec in doc.sections:
        sec.page_width, sec.page_height = Cm(21), Cm(29.7)  # A4
        sec.left_margin = sec.right_margin = Cm(3.18)
        sec.top_margin = sec.bottom_margin = Cm(2.54)
    styles = doc.styles
    for name in ["Normal", "Title", *[f"Heading {i}" for i in range(1, 7)], "Quote"]:
        try:
            _set_fonts(styles[name].element, _BODY_FONT_LATIN, _BODY_FONT_EAST_ASIA)
        except KeyError:
            continue
    doc.core_properties.author = "botsmith"
    return doc


def _text_width(doc: Any) -> int:
    """正文可用宽度（EMU）。"""
    sec = doc.sections[-1]
    return int(sec.page_width - sec.left_margin - sec.right_margin)


def _add_link(par: Any, url: str, text: str, size_pt: float | None = None) -> None:
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    r_id = par.part.relate_to(url, RT.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), r_id)
    run = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "0563C1")
    under = OxmlElement("w:u")
    under.set(qn("w:val"), "single")
    rpr.append(color)
    rpr.append(under)
    if size_pt:
        sz = OxmlElement("w:sz")
        sz.set(qn("w:val"), str(int(size_pt * 2)))
        rpr.append(sz)
    run.append(rpr)
    t = OxmlElement("w:t")
    t.text = text
    t.set(qn("xml:space"), "preserve")
    run.append(t)
    link.append(run)
    par._p.append(link)


def _style_code_run(run: Any, size_pt: float = 9.5) -> None:
    from docx.shared import Pt

    run.font.name = _CODE_FONT
    run.font.size = Pt(size_pt)
    _set_fonts(run._r, _CODE_FONT, _BODY_FONT_EAST_ASIA)


def _add_inline(par: Any, text: str, bold: bool = False, size_pt: float | None = None) -> None:
    """把一段带 **粗体** *斜体* `代码` [链接](url) 的文字加进段落。"""
    from docx.shared import Pt

    pos = 0

    def plain(s: str, **fmt: bool) -> None:
        if not s:
            return
        run = par.add_run(s)
        run.bold = bold or fmt.get("bold") or None
        if fmt.get("italic"):
            run.italic = True
        if size_pt:
            run.font.size = Pt(size_pt)

    for m in _INLINE.finditer(text):
        plain(text[pos : m.start()])
        pos = m.end()
        if m.group("b") is not None:
            plain(m.group("b"), bold=True)
        elif m.group("c") is not None:
            _style_code_run(par.add_run(m.group("c")), min(size_pt or 9.5, 9.5))
        elif m.group("lt") is not None:
            url = m.group("lu")
            if re.match(r"(?i)^(https?://|mailto:)", url):
                _add_link(par, url, m.group("lt"), size_pt)
            else:
                # 不是 http(s)/mailto 的链接（javascript:、file: 等）不做成可点击链接
                plain(f"{m.group('lt')}（{url}）")
        else:
            plain(m.group("i"), italic=True)
    plain(text[pos:])


def _shade_par(par: Any, fill: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    par._p.get_or_add_pPr().append(shd)


def _shade_cell(cell: Any, fill: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    cell._tc.get_or_add_tcPr().append(shd)


@dataclass
class _Picture:
    """已经准备好、可以直接插进文档的图。"""

    data: bytes
    caption: str
    descr: str = ""


@dataclass
class RenderContext:
    ws: Workspace
    mermaid_cache: dict[str, bytes] = field(default_factory=dict)


def prepare_blocks(blocks: list[tuple], ws: Workspace) -> list[tuple]:
    """
    先把图都准备好（读工作区图片、渲染 mermaid），再动文档。任何一张图出问题都在这里抛错，
    这样文档不会被改到一半。
    """
    images = sum(1 for b in blocks if b[0] in ("image", "mermaid"))
    if images > MAX_IMAGES_PER_CALL:
        raise LocalToolError(f"一次最多插入 {MAX_IMAGES_PER_CALL} 张图，请分多次")
    if sum(1 for b in blocks if b[0] == "mermaid") > MAX_MERMAID_PER_CALL:
        raise LocalToolError(f"一次最多渲染 {MAX_MERMAID_PER_CALL} 张 mermaid 图，请分多次")
    ctx = RenderContext(ws)
    out: list[tuple] = []
    for b in blocks:
        if b[0] == "mermaid":
            source = b[2]
            key = office_mermaid.cache_key(source)
            if key not in ctx.mermaid_cache:
                ctx.mermaid_cache[key] = office_mermaid.render_mermaid(source)
            src = CONTROL_CHARS.sub("", source).strip()
            descr = MERMAID_DESCR_PREFIX + src if len(src) <= MERMAID_DESCR_MAX else ""
            out.append(("picture", _Picture(ctx.mermaid_cache[key], b[1], descr)))
        elif b[0] == "image":
            out.append(("picture", _load_workspace_image(ws, b[1], b[2])))
        else:
            out.append(b)
    return out


def _load_workspace_image(ws: Workspace, alt: str, src: str) -> _Picture:
    if re.match(r"(?i)^[a-z][a-z0-9+.-]*:", src) or src.startswith("//"):
        raise LocalToolError(
            f"不支持网络或绝对地址的图片：{src}。图片要先放进工作目录（如 images/a.png），再用相对路径引用"
        )
    path = ws.resolve(src, suffixes=IMAGE_SUFFIXES)
    if not path.is_file():
        raise LocalToolError(f"图片 {src} 不存在")
    if path.stat().st_size > ws.max_file_bytes:
        raise LocalToolError(f"图片 {src} 超过单文件上限 {ws.max_file_bytes} 字节")
    return _Picture(path.read_bytes(), alt, "")


def _add_picture(doc: Any, pic: _Picture) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    par = doc.add_paragraph()
    par.alignment = WD_ALIGN_PARAGRAPH.CENTER
    try:
        shape = par.add_run().add_picture(io.BytesIO(pic.data))
    except Exception:
        raise LocalToolError("图片格式无法识别（只支持 PNG / JPG / GIF）") from None
    limit = _text_width(doc)
    if shape.width > limit:
        shape.height = int(shape.height * limit / shape.width)
        shape.width = limit
    if pic.descr:
        shape._inline.docPr.set("descr", pic.descr)
    if pic.caption:
        par.paragraph_format.keep_with_next = True
        cap = doc.add_paragraph()
        cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = cap.add_run(pic.caption)
        run.font.size = Pt(9)
        run.italic = True


def _add_table(doc: Any, rows: list[list[str]], have: set[str]) -> None:
    """表格：表头加底纹并在跨页时重复，列宽按内容比例分配，列多时缩小字号，行不跨页拆开。"""
    from docx.oxml import OxmlElement
    from docx.shared import Emu, Pt

    cols = max(len(r) for r in rows)
    table = doc.add_table(rows=len(rows), cols=cols)
    if "Table Grid" in have:
        table.style = "Table Grid"
    table.autofit = False
    weights = []
    for ci in range(cols):
        w = max(_display_width(_BR.sub(" ", r[ci])) if ci < len(r) else 0 for r in rows)
        weights.append(min(max(w, 4), 40))
    total = sum(weights)
    avail = _text_width(doc)
    col_widths = [Emu(int(avail * w / total)) for w in weights]
    for ci, w in enumerate(col_widths):
        table.columns[ci].width = w  # 同时设网格列宽，Word 和 WPS 都按这个排
    size = 10 if cols <= 5 else 9 if cols <= 8 else 8
    for ri, row in enumerate(rows):
        tr = table.rows[ri]
        trpr = tr._tr.get_or_add_trPr()
        trpr.append(OxmlElement("w:cantSplit"))
        if ri == 0:
            trpr.append(OxmlElement("w:tblHeader"))
        for ci in range(cols):
            cell = tr.cells[ci]
            cell.width = col_widths[ci]
            par = cell.paragraphs[0]
            par.paragraph_format.space_after = Pt(2)
            text = _BR.sub("\n", row[ci]) if ci < len(row) else ""
            _add_inline(par, text, bold=(ri == 0), size_pt=size)
            if ri == 0:
                _shade_cell(cell, "D9E2F3")
    # 表格后面空一行，免得和下一段贴在一起
    doc.add_paragraph().paragraph_format.space_after = Pt(0)


def render_blocks(doc: Any, blocks: list[tuple]) -> None:
    """把 prepare_blocks 处理过的块加到文档末尾。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm

    bullet_styles = ["List Bullet", "List Bullet 2", "List Bullet 3"]
    # 往别人做的 docx 里追加时，默认模板里的样式可能不存在，缺了就降级而不是报错
    have = {s.name for s in doc.styles}
    for b in blocks:
        kind = b[0]
        if kind == "heading":
            style = f"Heading {b[1]}"
            if style in have:
                par = doc.add_paragraph(style=style)
                _add_inline(par, b[2])
            else:
                par = doc.add_paragraph()
                _add_inline(par, b[2], bold=True)
        elif kind == "para":
            par = doc.add_paragraph()
            _add_inline(par, b[1])
        elif kind == "li":
            _, level, ordered, marker, text = b
            if ordered or bullet_styles[level] not in have:
                # 有序列表手写序号：Word 的自动编号会在文档里不同列表之间接着数
                par = doc.add_paragraph()
                par.paragraph_format.left_indent = Cm(0.9 + 0.8 * level)
                par.paragraph_format.first_line_indent = Cm(-0.7)
                par.add_run((marker if ordered else "•") + " ")
            else:
                par = doc.add_paragraph(style=bullet_styles[level])
            _add_inline(par, text)
        elif kind == "code":
            par = doc.add_paragraph()
            par.paragraph_format.left_indent = Cm(0.5)
            _shade_par(par, "F2F2F2")
            _style_code_run(par.add_run(b[1] if b[1] else " "))
        elif kind == "quote":
            par = doc.add_paragraph(style="Quote" if "Quote" in have else None)
            if "Quote" not in have:
                par.paragraph_format.left_indent = Cm(0.8)
            _add_inline(par, b[1])
        elif kind == "hr":
            par = doc.add_paragraph()
            ppr = par._p.get_or_add_pPr()
            border = OxmlElement("w:pBdr")
            bottom = OxmlElement("w:bottom")
            for k, v in (("w:val", "single"), ("w:sz", "6"), ("w:space", "1"), ("w:color", "999999")):
                bottom.set(qn(k), v)
            border.append(bottom)
            ppr.append(border)
        elif kind == "table":
            _add_table(doc, b[1], have)
        elif kind == "picture":
            _add_picture(doc, b[1])


def write_docx(ws: Workspace, args: dict[str, Any]) -> str:
    from docx import Document

    target, _overwrite, append, description = write_flags(ws, args, ".docx")
    md = args.get("markdown")
    if not isinstance(md, str):
        raise LocalToolError("markdown 必须是字符串")
    blocks = parse_markdown(md)
    if not blocks:
        raise LocalToolError("markdown 是空的，没有可写入的内容")
    blocks = prepare_blocks(blocks, ws)

    appending = append and target.exists()
    if appending:
        check_office_path(target, ".docx")
        try:
            doc = Document(str(target))
        except Exception:
            raise LocalToolError(f"{ws.display(target)} 不是有效的 docx，没法追加") from None
    else:
        doc = _new_document()
    render_blocks(doc, blocks)
    buf = io.BytesIO()
    doc.save(buf)
    data = buf.getvalue()
    commit(ws, target, data, description)
    pics = sum(1 for b in blocks if b[0] == "picture")
    extra = f"，含 {pics} 张图" if pics else ""
    if appending:
        return f"已追加到 {ws.display(target)}（文件现共 {len(data)} 字节{extra}）"
    return f"已写入 {ws.display(target)}（{len(data)} 字节{extra}）"


# --------------------------------------------------------------------------
# 读：docx -> 文本
# --------------------------------------------------------------------------


@dataclass
class _Seg:
    text: str
    bold: bool = False
    italic: bool = False
    code: bool = False
    url: str | None = None
    raw: bool = False  # 图片占位等，原样输出


@dataclass
class _ReadCtx:
    doc: Any
    images: int = 0
    tables: int = 0


def _iter_runs(el: Any, link: Any = None):
    """段落里的 run（和它所在的超链接元素）。穿透超链接、修订插入、智能标记、内容控件。"""
    from docx.oxml.ns import qn

    for ch in el:
        t = _tag(ch)
        if t == "r":
            yield ch, link
        elif t == "hyperlink":
            yield from _iter_runs(ch, ch)
        elif t in ("ins", "smartTag", "fldSimple", "moveTo"):
            yield from _iter_runs(ch, link)
        elif t == "sdt":
            content = ch.find(qn("w:sdtContent"))
            if content is not None:
                yield from _iter_runs(content, link)
        # del、moveFrom（被删除的内容）、书签、校对标记等跳过


def _image_placeholders(r_el: Any, ctx: _ReadCtx) -> tuple[list[str], list[str]]:
    """run 里的图片：返回（行内占位文字, 需要另起一段输出的 mermaid 源码块）。"""
    from docx.oxml.ns import qn

    inline: list[str] = []
    extras: list[str] = []
    for drawing in r_el.findall(qn("w:drawing")):
        holder = drawing.find(qn("wp:inline"))
        if holder is None:
            holder = drawing.find(qn("wp:anchor"))
        if holder is None or not list(drawing.iter(qn("a:blip"))):
            continue  # 没有图片数据（文本框、形状等），不读
        ctx.images += 1
        n = ctx.images
        docpr = holder.find(qn("wp:docPr"))
        descr = (docpr.get("descr") or docpr.get("title") or "").strip() if docpr is not None else ""
        name = (docpr.get("name") or "").strip() if docpr is not None else ""
        extent = holder.find(qn("wp:extent"))
        size = ""
        if extent is not None:
            try:
                size = f"，{int(extent.get('cx')) / 360000:.1f}×{int(extent.get('cy')) / 360000:.1f}cm"
            except (TypeError, ValueError):
                size = ""
        if descr.startswith(MERMAID_DESCR_PREFIX):
            inline.append(f"[图 {n}：mermaid 图，源码见下{size}]")
            extras.append("```mermaid\n" + descr[len(MERMAID_DESCR_PREFIX):] + "\n```")
        else:
            label = descr or name or "未命名"
            inline.append(f"[图 {n}：{label[:200]}{size}。图片内容读不到]")
    if r_el.findall(qn("w:pict")):
        ctx.images += 1
        inline.append(f"[图 {ctx.images}：旧版图片或形状。内容读不到]")
    return inline, extras


def _paragraph_segments(p_el: Any, ctx: _ReadCtx) -> tuple[list[_Seg], list[str]]:
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph
    from docx.text.run import Run

    para = Paragraph(p_el, ctx.doc)
    segs: list[_Seg] = []
    extras: list[str] = []
    rels = ctx.doc.part.rels
    for r_el, link in _iter_runs(p_el):
        url = None
        if link is not None:
            rid = link.get(qn("r:id"))
            if rid and rid in rels and rels[rid].is_external:
                url = rels[rid].target_ref
        run = Run(r_el, para)
        text = run.text
        inline, ex = _image_placeholders(r_el, ctx)
        extras.extend(ex)
        if inline:
            segs.append(_Seg(" ".join(inline), raw=True))
        if not text:
            continue
        try:
            sname = (run.style.name or "") if run.style is not None else ""
        except Exception:
            sname = ""
        font_name = (run.font.name or "").lower()
        segs.append(_Seg(
            text,
            bold=bool(run.bold) or sname == "Strong",
            italic=bool(run.italic) or sname == "Emphasis",
            code=font_name in _MONO_FONTS,
            url=url,
        ))
    return segs, extras


def _emit(segs: list[_Seg], strip_bold: bool) -> str:
    """把相邻同样式的片段合并，再输出成带 ** * ` [](url) 标记的文字。"""
    if strip_bold:
        # 整段都是粗体（标题、表头常这样）时不再加 ** 标记，免得满屏星号
        texts = [s for s in segs if not s.raw and s.text.strip()]
        if texts and all(s.bold for s in texts):
            segs = [_Seg(s.text, False, s.italic, s.code, s.url, s.raw) for s in segs]
    merged: list[_Seg] = []
    for s in segs:
        if (
            merged and not s.raw and not merged[-1].raw
            and (merged[-1].bold, merged[-1].italic, merged[-1].code, merged[-1].url)
            == (s.bold, s.italic, s.code, s.url)
        ):
            merged[-1].text += s.text
        else:
            merged.append(_Seg(s.text, s.bold, s.italic, s.code, s.url, s.raw))
    out: list[str] = []
    for s in merged:
        text = s.text
        if s.raw:
            out.append(text)
            continue
        body = text.strip(" \t")
        if not body or body.strip("\n") == "":
            out.append(text)
            continue
        lead = text[: len(text) - len(text.lstrip(" \t"))]
        trail = text[len(text.rstrip(" \t")):]
        if s.code:
            body = f"`{body}`"
        elif s.bold and s.italic:
            body = f"***{body}***"
        elif s.bold:
            body = f"**{body}**"
        elif s.italic:
            body = f"*{body}*"
        if s.url:
            body = body if body == s.url else f"[{body}]({s.url})"
        out.append(lead + body + trail)
    return "".join(out)


def _list_prefix(p_el: Any, style_name: str) -> str | None:
    from docx.oxml.ns import qn

    ppr = p_el.find(qn("w:pPr"))
    num = ppr.find(qn("w:numPr")) if ppr is not None else None
    level = 0
    is_list = False
    if num is not None:
        nid = num.find(qn("w:numId"))
        if nid is None or nid.get(qn("w:val")) != "0":
            is_list = True
            ilvl = num.find(qn("w:ilvl"))
            if ilvl is not None:
                try:
                    level = max(0, min(int(ilvl.get(qn("w:val"))), 5))
                except (TypeError, ValueError):
                    level = 0
    if style_name.startswith("List Number"):
        return "  " * level + "1. "
    if style_name.startswith("List Bullet") or is_list:
        return "  " * level + "- "
    return None


def _paragraph(p_el: Any, ctx: _ReadCtx, in_cell: bool = False) -> tuple[str, str, list[str]] | None:
    """返回 (种类, 文本, 要另起一段输出的内容)；空段落返回 None。种类：p / li。"""
    from docx.text.paragraph import Paragraph

    segs, extras = _paragraph_segments(p_el, ctx)
    try:
        sname = Paragraph(p_el, ctx.doc).style.name or ""
    except Exception:
        sname = ""
    level = _heading_level(p_el, ctx.doc)
    text = _emit(segs, strip_bold=(level is not None or in_cell)).strip()
    if not text and not extras:
        return None
    if level is not None and text:
        return "p", f"{'#' * min(level, 6)} {text}", extras
    prefix = _list_prefix(p_el, sname)
    if prefix is not None and text:
        return "li", prefix + text, extras
    return "p", text, extras


def _cell_text(tc: Any, ctx: _ReadCtx, depth: int = 0) -> str:
    """单元格内容压成一行：段落之间、换行用 <br>，列表项前加 •，嵌套表压成一段文字。"""
    items: list[str] = []
    for kind, el in _blocks(tc):
        if kind == "p":
            res = _paragraph(el, ctx, in_cell=True)
            if res is None:
                continue
            k, text, _extras = res
            text = text.replace("\n", "<br>")
            if k == "li":
                text = "• " + text.lstrip(" ").removeprefix("- ").removeprefix("1. ")
            items.append(text)
        elif depth < 2:
            rows = _table_rows(el, ctx, depth + 1)[0]
            flat = "；".join(" / ".join(c for c in r if c) for r in rows if any(r))
            items.append(f"[嵌套表：{flat}]" if flat else "[嵌套表]")
        else:
            items.append("[嵌套表]")
    return "<br>".join(items).replace("|", "\\|")


def _table_rows(tbl: Any, ctx: _ReadCtx, depth: int = 0) -> tuple[list[list[str]], bool]:
    from docx.oxml.ns import qn

    rows: list[list[str]] = []
    merged = False
    for tr in tbl.findall(qn("w:tr")):
        cells: list[str] = []
        for tc in tr.findall(qn("w:tc")):
            tcpr = tc.find(qn("w:tcPr"))
            span, vmerge = 1, None
            if tcpr is not None:
                gs = tcpr.find(qn("w:gridSpan"))
                if gs is not None:
                    try:
                        span = max(1, min(int(gs.get(qn("w:val")) or 1), 100))
                    except ValueError:
                        span = 1
                vm = tcpr.find(qn("w:vMerge"))
                if vm is not None:
                    vmerge = vm.get(qn("w:val")) or "continue"
            if vmerge == "continue":
                text = ""
                merged = True
            else:
                text = _cell_text(tc, ctx, depth)
            if span > 1 or vmerge == "restart":
                merged = True
            cells.append(text)
            cells.extend([""] * (span - 1))
        rows.append(cells)
    return rows, merged


def _table_markdown(tbl: Any, ctx: _ReadCtx) -> str:
    ctx.tables += 1
    rows, merged = _table_rows(tbl, ctx)
    if not rows:
        return f"[表 {ctx.tables}：空表]"
    width = max(len(r) for r in rows)
    lines = []
    for ri, r in enumerate(rows):
        r = r + [""] * (width - len(r))
        lines.append("| " + " | ".join(r) + " |")
        if ri == 0:
            lines.append("|" + "---|" * width)
    note = ""
    if merged:
        note = "\n（含合并单元格：被合并的区域只有左上角的格子有内容，其余显示为空）"
    return f"[表 {ctx.tables}]\n" + "\n".join(lines) + note


def extract_docx_text(path: Path) -> str:
    """按文档顺序抽出正文：标题转 #，列表转 -，粗体斜体和链接保留，表格转 Markdown 表。"""
    from docx import Document

    try:
        doc = Document(str(path))
    except Exception:
        raise LocalToolError(f"{path.name} 打不开，可能已损坏") from None

    ctx = _ReadCtx(doc)
    parts: list[tuple[str, str]] = []  # (种类, 文本)
    total = 0
    truncated = False
    for kind, el in _blocks(doc.element.body):
        items: list[tuple[str, str]] = []
        if kind == "p":
            res = _paragraph(el, ctx)
            if res is None:
                continue
            k, text, extras = res
            if text:
                items.append((k, text))
            items.extend(("p", x) for x in extras)
        else:
            items.append(("tbl", _table_markdown(el, ctx)))
        for item in items:
            parts.append(item)
            total += len(item[1])
        if total > MAX_EXTRACT_CHARS:
            truncated = True
            break

    out: list[str] = []
    prev = ""
    for kind, text in parts:
        if out:
            out.append("\n" if (kind == "li" and prev == "li") else "\n\n")
        out.append(text)
        prev = kind
    result = "".join(out)
    if truncated:
        result += f"\n\n[文档太长，只提取了前 {MAX_EXTRACT_CHARS} 字符左右，后面的内容没有读取]"
    return result


def read_docx(ws: Workspace, args: dict[str, Any]) -> str:
    target = existing_office(ws, args, ".docx")
    text = extract_docx_text(target)
    if not text.strip():
        return "（文档里没有文字内容）"
    return with_upload_notice(ws, target, slice_text(ws, text, args, noun="文档"))


# --------------------------------------------------------------------------
# 改：edit_docx
# --------------------------------------------------------------------------


def _para_runs(p_el: Any, para: Any) -> list[Any]:
    from docx.text.run import Run

    return [Run(r, para) for r, _ in _iter_runs(p_el)]


def _replace_in_paragraph(p_el: Any, doc: Any, pattern: re.Pattern[str], repl: str) -> int:
    """
    替换一个段落里的文字。Word 常把一句话拆进多个 run，所以先拼成整段找，
    再按位置写回涉及的 run：替换后的文字放进第一个涉及的 run（保留它的格式），其余涉及的 run 去掉被匹配的部分。
    """
    from docx.text.paragraph import Paragraph

    para = Paragraph(p_el, doc)
    runs = _para_runs(p_el, para)
    if not runs:
        return 0
    texts = [r.text for r in runs]
    full = "".join(texts)
    matches = list(pattern.finditer(full))
    if not matches:
        return 0
    starts = []
    pos = 0
    for t in texts:
        starts.append(pos)
        pos += len(t)
    new_texts = list(texts)
    for m in reversed(matches):
        s, e = m.span()
        if s == e:
            continue
        first = True
        for i, t in enumerate(texts):
            rs, re_ = starts[i], starts[i] + len(t)
            if re_ <= s or rs >= e:
                continue
            lo, hi = max(s, rs) - rs, min(e, re_) - rs
            cur = new_texts[i]
            if first:
                new_texts[i] = cur[:lo] + repl + cur[hi:]
                first = False
            else:
                new_texts[i] = cur[:lo] + cur[hi:]
    for run, old, new in zip(runs, texts, new_texts):
        if new != old:
            run.text = new
    return len(matches)


def _all_paragraph_elements(doc: Any, include_headers: bool) -> list[Any]:
    from docx.oxml.ns import qn

    roots = [doc.element.body]
    if include_headers:
        for sec in doc.sections:
            for part in (
                sec.header, sec.footer, sec.first_page_header, sec.first_page_footer,
                sec.even_page_header, sec.even_page_footer,
            ):
                try:
                    if not part.is_linked_to_previous:
                        roots.append(part._element)
                except Exception:
                    continue
    seen: list[Any] = []
    for root in roots:
        seen.extend(root.iter(qn("w:p")))
    return seen


def _children(doc: Any) -> list[Any]:
    return [c for c in doc.element.body.iterchildren() if _tag(c) not in ("sectPr", "")]


def _find_heading(doc: Any, text: str, occurrence: int) -> tuple[list[Any], int, int]:
    """返回 (body 子元素列表, 标题下标, 标题级别)。"""
    from docx.text.paragraph import Paragraph

    children = _children(doc)
    heads: list[tuple[int, int, str]] = []
    for i, c in enumerate(children):
        if _tag(c) != "p":
            continue
        level = _heading_level(c, doc)
        if level is not None:
            heads.append((i, level, Paragraph(c, doc).text.strip()))
    want = text.strip()
    exact = [h for h in heads if h[2] == want]
    pool = exact or [h for h in heads if want and want in h[2]]
    if not pool:
        names = "；".join(h[2][:30] for h in heads[:20]) or "（文档里没有标题）"
        raise LocalToolError(f"找不到标题「{want}」。现有标题：{names}")
    if occurrence > len(pool):
        raise LocalToolError(f"标题「{want}」只有 {len(pool)} 处，没有第 {occurrence} 处")
    if not exact and len(pool) > 1 and occurrence == 1:
        names = "；".join(h[2][:30] for h in pool[:10])
        raise LocalToolError(f"标题「{want}」匹配到多个：{names}。请写完整标题，或用 occurrence 指定")
    idx, level, _ = pool[occurrence - 1]
    return children, idx, level


def _section_end(doc: Any, children: list[Any], idx: int, level: int) -> int:
    """章节结束位置（不含）：下一个级别不低于本标题的标题，或文档末尾。"""
    for j in range(idx + 1, len(children)):
        if _tag(children[j]) == "p":
            lv = _heading_level(children[j], doc)
            if lv is not None and lv <= level:
                return j
    return len(children)


def _move_new_elements(doc: Any, before: list[Any], anchor: Any) -> int:
    """把渲染到文档末尾的新元素挪到 anchor 后面，返回挪了几个。"""
    old = set(before)
    new = [c for c in doc.element.body.iterchildren() if c not in old and _tag(c) != "sectPr"]
    for el in new:
        anchor.addnext(el)
        anchor = el
    return len(new)


def _insert_markdown(doc: Any, markdown: Any, ws: Workspace, anchor: Any) -> int:
    if not isinstance(markdown, str):
        raise LocalToolError("markdown 必须是字符串")
    blocks = parse_markdown(markdown)
    if not blocks:
        raise LocalToolError("markdown 是空的，没有可写入的内容")
    blocks = prepare_blocks(blocks, ws)
    before = list(doc.element.body.iterchildren())
    render_blocks(doc, blocks)
    return _move_new_elements(doc, before, anchor)


def _op_replace_text(doc: Any, op: dict[str, Any], ws: Workspace) -> str:
    find = op.get("find")
    repl = op.get("replace")
    if not isinstance(find, str) or not find:
        raise LocalToolError("find 必须是非空字符串")
    if not isinstance(repl, str):
        raise LocalToolError("replace 必须是字符串（要删除这段文字就传空字符串）")
    match_case = op.get("match_case", True)
    scope = op.get("scope", "body")
    if not isinstance(match_case, bool):
        raise LocalToolError("match_case 必须是布尔值")
    if scope not in ("body", "all"):
        raise LocalToolError("scope 只能是 body（正文）或 all（含页眉页脚）")
    pattern = re.compile(re.escape(find), 0 if match_case else re.I)
    # replace 里的反斜杠按字面量处理（用函数替换而不是 re.sub 的模板）
    total = 0
    for p_el in _all_paragraph_elements(doc, scope == "all"):
        total += _replace_in_paragraph(p_el, doc, pattern, repl)
    if total == 0:
        raise LocalToolError(
            f"没有找到「{find[:40]}」。可以先用 read_docx 确认原文（注意全角半角、空格）"
        )
    return f"替换 {total} 处"


def _occurrence(op: dict[str, Any]) -> int:
    occ = op.get("occurrence", 1)
    if isinstance(occ, bool) or not isinstance(occ, int) or occ < 1:
        raise LocalToolError("occurrence 必须是从 1 开始的整数")
    return occ


def _op_insert_after(doc: Any, op: dict[str, Any], ws: Workspace) -> str:
    where = op.get("where", "end")
    if where not in ("end", "start"):
        raise LocalToolError("where 只能是 end（章节末尾）或 start（紧跟标题）")
    children, idx, level = _find_heading(doc, str(op.get("heading", "")), _occurrence(op))
    if where == "start":
        anchor = children[idx]
    else:
        end = _section_end(doc, children, idx, level)
        anchor = children[end - 1]
    n = _insert_markdown(doc, op.get("markdown"), ws, anchor)
    return f"在「{str(op.get('heading'))[:30]}」{'下面' if where == 'start' else '章节末尾'}插入 {n} 个段落或表格"


def _check_removable(elements: list[Any]) -> None:
    from docx.oxml.ns import qn

    for el in elements:
        if any(True for _ in el.iter(qn("w:sectPr"))):
            raise LocalToolError("这一章含分节符（分页、横竖版切换等），整段替换或删除会破坏版式，请改用 replace_text 或在 Word 里手动处理")


def _op_replace_section(doc: Any, op: dict[str, Any], ws: Workspace) -> str:
    children, idx, level = _find_heading(doc, str(op.get("heading", "")), _occurrence(op))
    end = _section_end(doc, children, idx, level)
    old = children[idx + 1 : end]
    _check_removable(old)
    # 先渲染新内容（图渲染失败在这里就抛错，文档还没动）
    anchor = children[idx]
    n = _insert_markdown(doc, op.get("markdown"), ws, anchor)
    for el in old:
        el.getparent().remove(el)
    return f"替换「{str(op.get('heading'))[:30]}」章节的内容：删除 {len(old)} 个旧段落或表格，写入 {n} 个新的"


def _op_delete_section(doc: Any, op: dict[str, Any], ws: Workspace) -> str:
    children, idx, level = _find_heading(doc, str(op.get("heading", "")), _occurrence(op))
    end = _section_end(doc, children, idx, level)
    gone = children[idx:end]
    _check_removable(gone)
    for el in gone:
        el.getparent().remove(el)
    return f"删除章节「{str(op.get('heading'))[:30]}」（含标题共 {len(gone)} 个段落或表格）"


def _int_pos(op: dict[str, Any], key: str) -> int:
    v = op.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise LocalToolError(f"{key} 必须是从 1 开始的整数")
    return v


def _get_table(doc: Any, op: dict[str, Any]) -> Any:
    from docx.table import Table

    tables = _top_tables(doc)
    n = _int_pos(op, "table")
    if n > len(tables):
        raise LocalToolError(f"文档里只有 {len(tables)} 个表格，没有第 {n} 个（编号和 read_docx 里的「[表 N]」一致）")
    return Table(tables[n - 1], doc)


def _set_cell_text(tc: Any, text: str, table: Any) -> None:
    """把单元格内容换成 text：保留第一个 run 的字体格式，多余的段落和 run 去掉。"""
    from docx.oxml.ns import qn
    from docx.table import _Cell

    cell = _Cell(tc, table)
    paras = cell.paragraphs
    first = paras[0]
    for p in paras[1:]:
        p._p.getparent().remove(p._p)
    rpr = None
    for r_el, _ in _iter_runs(first._p):
        found = r_el.find(qn("w:rPr"))
        if found is not None:
            rpr = copy.deepcopy(found)
        break
    for child in list(first._p):
        if _tag(child) != "pPr":
            first._p.remove(child)
    run = first.add_run(CONTROL_CHARS.sub("", text))
    if rpr is not None:
        run._r.insert(0, rpr)


def _op_set_cell(doc: Any, op: dict[str, Any], ws: Workspace) -> str:
    table = _get_table(doc, op)
    r, c = _int_pos(op, "row"), _int_pos(op, "col")
    text = op.get("text")
    if not isinstance(text, str):
        raise LocalToolError("text 必须是字符串")
    rows, cols = len(table.rows), len(table.columns)
    if r > rows or c > cols:
        raise LocalToolError(f"表 {op.get('table')} 有 {rows} 行 {cols} 列，没有第 {r} 行第 {c} 列")
    cell = table.cell(r - 1, c - 1)
    _set_cell_text(cell._tc, text, table)
    return f"表 {op.get('table')} 第 {r} 行第 {c} 列已改"


def _row_has_merge(tr: Any) -> bool:
    from docx.oxml.ns import qn

    return bool(tr.findall(".//" + qn("w:gridSpan")) or tr.findall(".//" + qn("w:vMerge")))


def _op_add_table_row(doc: Any, op: dict[str, Any], ws: Workspace) -> str:
    from docx.oxml.ns import qn

    table = _get_table(doc, op)
    cells = op.get("cells")
    if not isinstance(cells, list) or not all(isinstance(x, str) for x in cells):
        raise LocalToolError("cells 必须是字符串数组，按列顺序")
    trs = table._tbl.findall(qn("w:tr"))
    after = op.get("after_row")
    ref_idx = len(trs) if after is None else _int_pos(op, "after_row")
    if ref_idx > len(trs):
        raise LocalToolError(f"表 {op.get('table')} 只有 {len(trs)} 行")
    ref = trs[ref_idx - 1]
    if _row_has_merge(ref):
        raise LocalToolError("用来复制格式的那一行含合并单元格，不能直接复制。请用 after_row 指定一个普通行")
    new = copy.deepcopy(ref)
    tcs = new.findall(qn("w:tc"))
    if len(cells) > len(tcs):
        raise LocalToolError(f"表 {op.get('table')} 只有 {len(tcs)} 列，给了 {len(cells)} 个值")
    for i, tc in enumerate(tcs):
        _set_cell_text(tc, cells[i] if i < len(cells) else "", table)
    ref.addnext(new)
    return f"表 {op.get('table')} 在第 {ref_idx} 行后加了一行"


def _op_delete_table_row(doc: Any, op: dict[str, Any], ws: Workspace) -> str:
    from docx.oxml.ns import qn

    table = _get_table(doc, op)
    trs = table._tbl.findall(qn("w:tr"))
    r = _int_pos(op, "row")
    if r > len(trs):
        raise LocalToolError(f"表 {op.get('table')} 只有 {len(trs)} 行")
    if len(trs) == 1:
        raise LocalToolError("不能删掉表格的最后一行")
    if any(_row_has_merge(tr) for tr in trs):
        raise LocalToolError("这个表含合并单元格，删行会破坏合并区域，请在 Word 里手动处理")
    trs[r - 1].getparent().remove(trs[r - 1])
    return f"表 {op.get('table')} 删除第 {r} 行"


_DOCX_OPS = {
    "replace_text": _op_replace_text,
    "insert_after": _op_insert_after,
    "replace_section": _op_replace_section,
    "delete_section": _op_delete_section,
    "set_cell": _op_set_cell,
    "add_table_row": _op_add_table_row,
    "delete_table_row": _op_delete_table_row,
}


def edit_docx(ws: Workspace, args: dict[str, Any]) -> str:
    from docx import Document

    target = existing_office(ws, args, ".docx")
    ops = ops_arg(args, MAX_EDIT_OPS)
    try:
        doc = Document(str(target))
    except Exception:
        raise LocalToolError(f"{ws.display(target)} 打不开，可能已损坏") from None

    done: list[str] = []
    for i, op in enumerate(ops, 1):
        fn = _DOCX_OPS.get(op["op"])
        if fn is None:
            raise LocalToolError(
                f"第 {i} 个操作的 op「{op['op']}」不认识。可用：{'、'.join(_DOCX_OPS)}。文档没有被修改"
            )
        try:
            done.append(f"{i}. {fn(doc, op, ws)}")
        except LocalToolError as e:
            raise LocalToolError(f"第 {i} 个操作（{op['op']}）失败：{e}。文档没有被修改") from None
    buf = io.BytesIO()
    doc.save(buf)
    out = commit_edit(ws, target, args, ".docx", buf.getvalue())
    if out == target:
        head = f"已修改 {ws.display(target)}："
    else:
        head = f"已另存为 {ws.display(out)}（原文件 {ws.display(target)} 没动）："
    return head + "\n" + "\n".join(done)
