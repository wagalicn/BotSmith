"""
Word（.docx）和 Excel（.xlsx）工具：read_docx / write_docx / edit_docx、read_xlsx / write_xlsx / edit_xlsx。

依赖可选的第三方库 python-docx 和 openpyxl（pip install 'botsmith[office]'）。
启用了这些工具却没装库时，启动就报错并说明怎么装，不会静默跳过。

实现分在几个模块里，这里只放工具说明和注册：
- office_common：依赖检查、压缩包安全检查、参数校验、原子提交
- office_docx：Word 的读、写、改
- office_xlsx：Excel 的读、写、改
- office_mermaid：把 Mermaid 图渲染成 PNG 插进 Word

安全要点：
- 打开任何 Word/Excel 前先检查压缩包（条目数、解压后总大小、加密、宏）。
- Excel 里模型写的字符串一律存成文本，不会被当成公式执行。公式只能显式写成
  {"formula": "=..."}，并且只允许白名单里的函数。
- 编辑工具先在内存里做完所有操作，全部成功才写回，任何一步失败文件原样不动。
- 只处理新版 .docx / .xlsx，不处理带宏的 .docm / .xlsm 和旧版 .doc / .xls。
"""

from __future__ import annotations

from typing import Any, Callable

from botkit import office_docx, office_mermaid, office_xlsx
from botkit.local_tools import (
    DEFAULT_READ_CHARS,
    MAX_DESCRIPTION_CHARS,
    Workspace,
)
from botkit.office_common import (  # noqa: F401  (给 local_tools 和测试用)
    OFFICE_TOOL_NAMES,
    check_office_bytes,
    require_dependencies,
)

Handler = Callable[[Workspace, dict[str, Any]], str]


def _mermaid_note() -> str:
    if office_mermaid.available():
        return (
            "```mermaid 代码块会渲染成图片插进文档（流程图、时序图等，语法必须正确，"
            "否则整次写入会被拒绝，错误里有原因；代码块的 ```mermaid 后面可以写图的标题，如 "
            "```mermaid 审批流程）。"
        )
    return (
        "这台服务器还没装 mermaid 渲染器，画不了图。需要流程图等时，不要用字符画（ASCII）代替："
        "把 mermaid 源码放进 ```text 代码块，并明确告诉用户这台服务器还不能出图，"
        "管理员运行 python -m botkit setup-mermaid 安装后就可以。"
    )


def office_specs(ws: Workspace) -> dict[str, tuple[str, dict[str, Any], Handler]]:
    desc_prop = {
        "type": "string",
        "description": (
            "一句话说明这个文件是什么，不超过 "
            f"{MAX_DESCRIPTION_CHARS} 字。会出现在后续对话的产出物清单里，建议创建时就写"
        ),
    }
    save_as_prop = {
        "type": "string",
        "description": "另存为这个新文件，原文件不动；不传就直接改原文件",
    }
    overwrite_prop = {"type": "boolean", "description": "目标文件已存在时是否覆盖，默认 false"}
    read_props = {
        "offset": {
            "type": "integer",
            "description": "从第几个字符开始读，默认 0。续读时用上一次返回里提示的值",
        },
        "limit": {
            "type": "integer",
            "description": (
                f"最多读多少字符，默认 {min(DEFAULT_READ_CHARS, ws.max_read_chars)}，"
                f"最大 {ws.max_read_chars}"
            ),
        },
    }
    return {
        "write_docx": (
            "生成 Word 文档（.docx）。内容用 Markdown 写，支持：# 标题（1–6 级）、段落、"
            "- 无序列表和 1. 有序列表（可嵌套）、| 表格 |（单元格里换行写 <br>）、**粗体**、*斜体*、"
            "`行内代码`、代码块、> 引用、--- 分隔线、[文字](https://链接)。"
            "单独一行的 ![图的说明](images/a.png) 会把工作目录里的图片插进去（说明作为图注），"
            "不支持网络图片。" + _mermaid_note() +
            "表格不支持合并单元格。文件已存在时默认拒绝，传 overwrite=true 才覆盖。"
            "内容较长时分段写：第一段正常创建，后续每段传 append=true 接在文档末尾，"
            "每段建议不超过 15000 字符。要修改已有文档，用 edit_docx，不要重写整篇。"
            "生成的文档是 A4，中文用微软雅黑，表格表头有底纹且跨页重复。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径，扩展名必须是 .docx，如 reports/周报.docx"},
                    "markdown": {
                        "type": "string",
                        "description": "文档内容（Markdown）；分段写时只放当前这一段",
                    },
                    "description": desc_prop,
                    "overwrite": overwrite_prop,
                    "append": {
                        "type": "boolean",
                        "description": "接在已有 docx 的末尾追加（文件不存在则新建），默认 false。"
                        "不能和 overwrite 同时为 true",
                    },
                },
                "required": ["path", "markdown"],
            },
            office_docx.write_docx,
        ),
        "read_docx": (
            "读取 Word 文档（.docx）的内容，转成 Markdown 风格的文字：标题（#）、段落、列表、"
            "粗体 **x**、斜体 *x*、链接 [文字](地址)、表格（前面标「[表 N]」，编号可用于 edit_docx）。"
            "表格里有合并单元格、嵌套表、单元格内多行（用 <br> 表示）时会在表后注明。"
            "图片读不到内容，只给出位置、说明文字和尺寸；用 mermaid 生成的图会还原出源码。"
            "页眉页脚、批注、脚注、文本框读不到。不支持 .doc。"
            f"较长时分段读：每次最多 {ws.max_read_chars} 字符，offset 和 limit 按字符计。"
            "返回末尾一定会注明读到了哪里：写着「还有 N 字符未读」就按提示的 offset 继续读；"
            "写着「已读完」就不要再读。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径，如 uploads/合同.docx"},
                    **read_props,
                },
                "required": ["path"],
            },
            office_docx.read_docx,
        ),
        "edit_docx": (
            "修改已有的 Word 文档（.docx），不用重写整篇。operations 是按顺序执行的操作数组，"
            "全部成功才会保存，任何一步失败文档原样不动。操作（op）：\n"
            "- replace_text：{find, replace, match_case=true, scope='body'|'all'}，替换文字（跨格式也能替换，保留原格式；"
            "scope=all 同时改页眉页脚；找不到会报错）\n"
            "- insert_after：{heading, markdown, where='end'|'start', occurrence=1}，在某个标题所在章节的末尾"
            "（或紧跟标题）插入 Markdown 内容\n"
            "- replace_section：{heading, markdown}，保留标题，把这一章的内容整个换成新的\n"
            "- delete_section：{heading}，删掉标题和整章内容\n"
            "- set_cell：{table, row, col, text}，改表格单元格（table 是 read_docx 里「[表 N]」的 N，行列从 1 数）\n"
            "- add_table_row：{table, cells:[...], after_row}，在表格里加一行（复制 after_row 或最后一行的格式）\n"
            "- delete_table_row：{table, row}\n"
            "heading 写标题文字（先用 read_docx 确认）。章节指从标题到下一个同级或更高级标题之前。"
            "含分节符的章节不能整段替换或删除。Markdown 的写法同 write_docx，图和 mermaid 也一样。"
            "传 save_as 可以另存为新文件，原文件不动。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "要修改的 .docx，相对路径"},
                    "operations": {
                        "type": "array",
                        "description": f"操作列表，最多 {office_docx.MAX_EDIT_OPS} 个",
                        "items": {
                            "type": "object",
                            "properties": {"op": {"type": "string"}},
                            "required": ["op"],
                        },
                    },
                    "save_as": save_as_prop,
                    "overwrite": overwrite_prop,
                    "description": desc_prop,
                },
                "required": ["path", "operations"],
            },
            office_docx.edit_docx,
        ),
        "write_xlsx": (
            "生成 Excel 工作簿（.xlsx）。sheets 是工作表数组，每个工作表有 name、header（表头，可选，"
            "会加粗并冻结首行）、rows（数据，每行一个数组）。单元格可以是字符串、数字、布尔、null。"
            "字符串一律按文本存储（即使以 = 开头也只是文字）；数字请直接传数字而不是字符串，"
            "日期传 \"2026-11-30\" 这样的文本。需要公式时，单元格写成 {\"formula\": \"=SUM(B2:B10)\"}，"
            "只允许常用的计算和文本函数（SUM、AVERAGE、COUNT、MIN、MAX、IF、ROUND、SUMIF、"
            "COUNTIF、VLOOKUP、INDEX、MATCH、LEFT、MID、TEXT 等），不允许外部引用。"
            "文件已存在时默认拒绝，传 overwrite=true 才覆盖。数据多时分批写：第一批创建，"
            "后续传 append=true，同名工作表的数据接在已有行之后。"
            "要改已有单元格、插入或删除行，用 edit_xlsx。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径，扩展名必须是 .xlsx，如 reports/统计.xlsx"},
                    "sheets": {
                        "type": "array",
                        "description": f"工作表，最多 {office_xlsx.MAX_SHEETS} 个",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "description": "工作表名，最长 31 个字符"},
                                "header": {
                                    "type": "array",
                                    "items": {},
                                    "description": "表头，一行。追加到已有工作表时会被忽略",
                                },
                                "rows": {
                                    "type": "array",
                                    "items": {"type": "array", "items": {}},
                                    "description": "数据行，每行是一个数组",
                                },
                            },
                            "required": ["name"],
                        },
                    },
                    "description": desc_prop,
                    "overwrite": overwrite_prop,
                    "append": {
                        "type": "boolean",
                        "description": "往已有 xlsx 里追加（文件不存在则新建），默认 false。"
                        "不能和 overwrite 同时为 true",
                    },
                },
                "required": ["path", "sheets"],
            },
            office_xlsx.write_xlsx,
        ),
        "read_xlsx": (
            "读取 Excel 工作簿（.xlsx）的数据。每次返回一个工作表的一段行，每行开头是行号，"
            "单元格用 | 分隔。返回开头会列出所有工作表的名字和大致大小。默认读第一个工作表的前 "
            f"{office_xlsx.DEFAULT_READ_ROWS} 行；行多时用 start_row 翻页，返回末尾会提示下一次的 start_row，"
            "写着「已读到工作表末尾」就不要再读。公式默认显示算好的值；不支持 .xls。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径，如 uploads/销售.xlsx"},
                    "sheet": {"type": "string", "description": "工作表名，默认第一个"},
                    "start_row": {"type": "integer", "description": "从第几行开始读（从 1 数），默认 1"},
                    "max_rows": {
                        "type": "integer",
                        "description": (
                            f"最多读多少行，默认 {office_xlsx.DEFAULT_READ_ROWS}，"
                            f"最大 {office_xlsx.MAX_READ_ROWS}"
                        ),
                    },
                    "formulas": {
                        "type": "boolean",
                        "description": "为 true 时显示公式本身（如 =SUM(A1:A3)）而不是算出的值，默认 false",
                    },
                },
                "required": ["path"],
            },
            office_xlsx.read_xlsx,
        ),
        "render_mermaid": (
            "把 mermaid 源码渲染成 PNG 图片，存进工作目录（流程图 flowchart、时序图 sequenceDiagram、"
            "状态图、甘特图等）。出图后，在 write_docx / edit_docx 的 Markdown 里单独一行写 "
            "![图注](images/xxx.png) 就能把它插进 Word；也能用于其他需要图片的地方。"
            "语法有误会报错并给出原因，改正后重试。"
            + ("" if office_mermaid.available() else
               "注意：这台服务器还没装渲染器，调用会失败；需要管理员运行 python -m botkit setup-mermaid。"),
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径，扩展名必须是 .png，如 images/审批流程.png"},
                    "source": {"type": "string", "description": "mermaid 源码，不要带 ``` 围栏"},
                    "description": desc_prop,
                    "overwrite": overwrite_prop,
                },
                "required": ["path", "source"],
            },
            office_mermaid.render_to_file,
        ),
        "edit_xlsx": (
            "修改已有的 Excel 工作簿（.xlsx），不用重写整个文件。operations 是按顺序执行的操作数组，"
            "全部成功才会保存，任何一步失败文件原样不动。操作（op）：\n"
            "- set：{sheet, cell:'B3', value}，改一个单元格（value 规则同 write_xlsx，null 表示清空，公式写 {formula}）\n"
            "- set_rows：{sheet, start_cell:'A10', rows:[[...]]}，从某个格起写一块数据\n"
            "- insert_rows：{sheet, at, count=1}，在第 at 行前插入空行；删除用 delete_rows：{sheet, at, count=1}。"
            "公式里的引用会同步调整；删到被公式引用的行会报错。有合并单元格、条件格式、数据验证时不能插删行\n"
            "- add_sheet：{name, header, rows}；rename_sheet：{sheet, new_name}；delete_sheet：{sheet}"
            "（有公式引用的工作表不能改名或删除）\n"
            "行列都从 1 数。含形状、文本框、控件的工作簿直接改会丢掉它们，需要传 save_as 另存为新文件。"
            "传 save_as 可以另存为新文件，原文件不动。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "要修改的 .xlsx，相对路径"},
                    "operations": {
                        "type": "array",
                        "description": f"操作列表，最多 {office_xlsx.MAX_EDIT_OPS} 个",
                        "items": {
                            "type": "object",
                            "properties": {"op": {"type": "string"}},
                            "required": ["op"],
                        },
                    },
                    "save_as": save_as_prop,
                    "overwrite": overwrite_prop,
                    "description": desc_prop,
                },
                "required": ["path", "operations"],
            },
            office_xlsx.edit_xlsx,
        ),
    }
