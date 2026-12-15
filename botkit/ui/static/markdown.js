/**
 * 小型 Markdown 渲染器：把模型回复渲染成 HTML 给聊天气泡和提示词预览用。
 *
 * 没有第三方依赖，也不需要构建步骤。支持：标题、段落（行内换行保留为 <br>）、
 * 粗体/斜体/删除线、行内代码、围栏代码块（含语言）、有序/无序列表（可嵌套）、
 * 引用、分隔线、GFM 表格（含对齐）、链接和裸链接。
 *
 * 安全：所有来自文本的内容先转义再拼接，只会输出下面这几种标签：
 *   p br strong em del code pre a h1-h6 ul ol li blockquote hr div table thead tbody tr th td
 * 属性只有 href（仅 http/https/mailto）、target、rel、class（代码语言）、start（数字）、
 * style（固定的 text-align）。图片不加载（防外部追踪和大图），只显示「[图片：说明]」。
 *
 * 流式输出时会被反复调用：没写完的代码块按到末尾处理，没写完的表格先当普通段落。
 */

const MD_FENCE = /^\s{0,3}(`{3,}|~{3,})\s*([\w+#.-]*)/;
const MD_FENCE_CLOSE = /^\s{0,3}(`{3,}|~{3,})\s*$/;
const MD_HEADING = /^\s{0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$/;
const MD_HR = /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/;
const MD_QUOTE = /^\s{0,3}>\s?(.*)$/;
const MD_LIST = /^([ \t]*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const MD_TABLE_SEP = /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;
// 嵌套（引用套引用、列表套列表）的深度上限，防止异常输入把调用栈撑爆
const MD_MAX_DEPTH = 8;

function mdEscape(s) {
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function renderMarkdown(src) {
  // \u0000 和 \u0001 留作内部占位符，输入里出现的先去掉
  const text = String(src == null ? "" : src)
    .replace(/\r\n?/g, "\n")
    .replace(/[\u0000\u0001]/g, "");
  return mdBlocks(text.split("\n"), 0);
}

function mdIndent(line) {
  return line.match(/^[ \t]*/)[0].replace(/\t/g, "    ").length;
}

function mdIsTableSep(line) {
  return line.includes("|") && line.includes("-") && MD_TABLE_SEP.test(line);
}

/** 第 i 行是不是一个新块的开头（段落遇到它就结束） */
function mdStartsBlock(lines, i) {
  const line = lines[i];
  return (
    MD_FENCE.test(line) ||
    MD_HEADING.test(line) ||
    MD_HR.test(line) ||
    MD_QUOTE.test(line) ||
    MD_LIST.test(line) ||
    (line.includes("|") && i + 1 < lines.length && mdIsTableSep(lines[i + 1]))
  );
}

function mdBlocks(lines, depth) {
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim() === "") {
      i++;
      continue;
    }

    // 围栏代码块
    let m = line.match(MD_FENCE);
    if (m) {
      const fence = m[1];
      const lang = m[2];
      const body = [];
      i++;
      while (i < lines.length) {
        const close = lines[i].match(MD_FENCE_CLOSE);
        if (close && close[1][0] === fence[0] && close[1].length >= fence.length) {
          i++;
          break;
        }
        body.push(lines[i]);
        i++;
      }
      const cls = lang ? ` class="lang-${mdEscape(lang)}"` : "";
      out.push(`<pre><code${cls}>${mdEscape(body.join("\n"))}</code></pre>`);
      continue;
    }

    m = line.match(MD_HEADING);
    if (m) {
      const level = m[1].length;
      out.push(`<h${level}>${mdInline(m[2])}</h${level}>`);
      i++;
      continue;
    }

    if (MD_HR.test(line)) {
      out.push("<hr>");
      i++;
      continue;
    }

    if (MD_QUOTE.test(line)) {
      const inner = [];
      while (i < lines.length && MD_QUOTE.test(lines[i])) {
        inner.push(lines[i].match(MD_QUOTE)[1]);
        i++;
      }
      out.push(
        depth >= MD_MAX_DEPTH
          ? `<p>${inner.map((l) => mdInline(l)).join("<br>")}</p>`
          : `<blockquote>${mdBlocks(inner, depth + 1)}</blockquote>`
      );
      continue;
    }

    if (MD_LIST.test(line)) {
      const [html, next] = mdList(lines, i, depth);
      out.push(html);
      i = next;
      continue;
    }

    if (line.includes("|") && i + 1 < lines.length && mdIsTableSep(lines[i + 1])) {
      const [html, next] = mdTable(lines, i);
      out.push(html);
      i = next;
      continue;
    }

    // 普通段落：连续的非空行，遇到新块开头为止。行内换行保留成 <br>
    const para = [line];
    i++;
    while (i < lines.length && lines[i].trim() !== "" && !mdStartsBlock(lines, i)) {
      para.push(lines[i]);
      i++;
    }
    out.push(`<p>${para.map((l) => mdInline(l.trim())).join("<br>")}</p>`);
  }
  return out.join("\n");
}

function mdList(lines, start, depth) {
  const first = lines[start].match(MD_LIST);
  const base = mdIndent(first[1]);
  const ordered = /\d/.test(first[2]);
  const startNum = ordered ? parseInt(first[2], 10) : 1;
  const items = [];
  let i = start;

  while (i < lines.length) {
    const m = lines[i].match(MD_LIST);
    if (!m) break;
    const indent = mdIndent(m[1]);
    if (indent < base) break;

    if (indent > base) {
      if (!items.length) break;
      if (depth >= MD_MAX_DEPTH) {
        // 嵌套太深：不再递归，并进上一项的文字里
        items[items.length - 1].text += "\n" + m[3];
        i++;
        continue;
      }
      const [html, next] = mdList(lines, i, depth + 1);
      items[items.length - 1].sub += html;
      i = next;
      continue;
    }

    // 同一层：有序和无序切换时，这个列表到此为止
    if (/\d/.test(m[2]) !== ordered) break;

    items.push({ text: m[3], sub: "" });
    i++;

    // 续行：缩进比列表标记深、又不是新块的行，并进当前项
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !MD_LIST.test(lines[i]) &&
      mdIndent(lines[i]) > base &&
      !mdStartsBlock(lines, i)
    ) {
      items[items.length - 1].text += "\n" + lines[i].trim();
      i++;
    }

    // 项与项之间允许空一行，空行后面还是同层或更深的列表项就继续
    if (i < lines.length && lines[i].trim() === "") {
      let j = i;
      while (j < lines.length && lines[j].trim() === "") j++;
      const next = j < lines.length ? lines[j].match(MD_LIST) : null;
      if (next && mdIndent(next[1]) >= base) i = j;
      else break;
    }
  }

  const tag = ordered ? "ol" : "ul";
  const startAttr = ordered && startNum !== 1 ? ` start="${startNum}"` : "";
  const body = items
    .map((it) => `<li>${it.text.split("\n").map(mdInline).join("<br>")}${it.sub}</li>`)
    .join("");
  return [`<${tag}${startAttr}>${body}</${tag}>`, i];
}

/** 把一行表格拆成单元格。支持 \| 转义，不依赖正则后行断言（旧版 Safari 不认）。 */
function mdSplitRow(row) {
  let r = row.trim();
  if (r.startsWith("|")) r = r.slice(1);
  if (r.endsWith("|") && !r.endsWith("\\|")) r = r.slice(0, -1);
  const cells = [];
  let cur = "";
  for (let k = 0; k < r.length; k++) {
    const ch = r[k];
    if (ch === "\\" && r[k + 1] === "|") {
      cur += "|";
      k++;
    } else if (ch === "|") {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += ch;
    }
  }
  cells.push(cur.trim());
  return cells;
}

function mdTable(lines, start) {
  const header = mdSplitRow(lines[start]);
  const aligns = mdSplitRow(lines[start + 1]).map((c) => {
    if (/^:-+:$/.test(c)) return "center";
    if (/^-+:$/.test(c)) return "right";
    if (/^:-+$/.test(c)) return "left";
    return "";
  });
  let i = start + 2;
  const rows = [];
  while (i < lines.length && lines[i].trim() !== "" && lines[i].includes("|")) {
    rows.push(mdSplitRow(lines[i]));
    i++;
  }
  const n = header.length;
  const cell = (tag, text, k) => {
    const a = aligns[k] ? ` style="text-align:${aligns[k]}"` : "";
    return `<${tag}${a}>${mdInline(text || "")}</${tag}>`;
  };
  const head = header.map((c, k) => cell("th", c, k)).join("");
  const body = rows
    .map((r) => {
      const cells = [];
      for (let k = 0; k < n; k++) cells.push(cell("td", r[k], k)); // 多的丢掉，少的补空
      return `<tr>${cells.join("")}</tr>`;
    })
    .join("");
  return [
    `<div class="md-table"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`,
    i,
  ];
}

function mdInline(text) {
  const stash = [];
  const hold = (html) => {
    stash.push(html);
    return `\u0001${stash.length - 1}\u0001`;
  };
  let s = String(text);

  // 1. 行内代码先拿出来，里面的符号不再被当作 Markdown
  s = s.replace(/`([^`\n]+)`/g, (_, code) => hold(`<code>${mdEscape(code)}</code>`));

  // 2. 转义：此后 s 里不会再有原始的 < > " '
  s = mdEscape(s);

  // 3. 图片不加载，只留说明文字
  // 说明文字和地址都限长：没有上限时，大量没闭合的「![」会让每个起点都扫到行尾，耗时成平方增长
  s = s.replace(/!\[([^\]\n]{0,200})\]\(([^)\s]{0,4000})\)/g, (_, alt) => (alt ? `[图片：${alt}]` : "[图片]"));

  // 4. 链接：只认 http / https / mailto，别的协议（javascript: 等）只留文字
  s = s.replace(
    /\[([^\]\n]{1,200})\]\(([^)\s]{1,4000})(?:\s+&quot;[^)]{0,200}&quot;)?\)/g,
    (_, label, url) => {
      if (!/^(?:https?:\/\/|mailto:)/i.test(url)) return label;
      return hold(`<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`);
    }
  );

  // 5. 裸链接：只取 ASCII 的 URL 字符，后面紧跟中文也不会被吞掉；结尾的标点不算链接的一部分
  s = s.replace(
    /(^|[^\w"'=\/])((?:https?:\/\/)(?:(?!&quot;|&lt;|&gt;|&#39;)[A-Za-z0-9\-._~:\/?#@!$&*+,;=%()\[\]])+)/g,
    (m, pre, url) => {
      let trail = "";
      const t = url.match(/[.,;:!?)\]]+$/);
      if (t) {
        trail = t[0];
        url = url.slice(0, -trail.length);
      }
      if (!url || /^https?:\/\/$/i.test(url)) return m;
      return pre + hold(`<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`) + trail;
    }
  );

  // 6. 强调。下划线和星号的斜体要求两侧不是字母数字，避免把 snake_case、2*3*4 吃掉
  s = s
    .replace(/\*\*(?=\S)([\s\S]*?\S)\*\*/g, "<strong>$1</strong>")
    .replace(/__(?=\S)([\s\S]*?\S)__/g, "<strong>$1</strong>")
    .replace(/~~(?=\S)([\s\S]*?\S)~~/g, "<del>$1</del>")
    .replace(/(^|[^*\w])\*(?=[^\s*])([^*\n]*?[^\s*])\*(?![*\w])/g, "$1<em>$2</em>")
    .replace(/(^|[^_\w])_(?=[^\s_])([^_\n]*?[^\s_])_(?![_\w])/g, "$1<em>$2</em>");

  // 7. 把拿出去的片段放回来（链接标签里可能还套着行内代码，所以多换几轮）
  for (let k = 0; k < 6 && /\u0001\d+\u0001/.test(s); k++) {
    s = s.replace(/\u0001(\d+)\u0001/g, (_, n) => stash[Number(n)] || "");
  }
  return s;
}

// 在 Node 里做测试时可以 require 进来；浏览器里它就是个普通脚本，函数是全局的
if (typeof module !== "undefined" && module.exports) {
  module.exports = { renderMarkdown };
}
