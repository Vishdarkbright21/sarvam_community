(function (global) {
  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function slugify(text) {
    return String(text || "")
      .toLowerCase()
      .replace(/[^\p{L}\p{N}\s-]/gu, "")
      .trim()
      .replace(/\s+/g, "-") || "section";
  }

  function sanitizeUrl(rawUrl) {
    const url = String(rawUrl || "").trim();
    if (!url) return "";
    if (url.startsWith("#") || url.startsWith("/")) {
      return url.startsWith("//") ? "" : url;
    }
    if (/^(https?|mailto):/i.test(url)) {
      return url;
    }
    if (/^[a-z][a-z0-9+.-]*:/i.test(url)) {
      return "";
    }
    return url;
  }

  function renderInline(text) {
    const placeholders = [];
    function stash(html) {
      const token = `\u0000P${placeholders.length}\u0000`;
      placeholders.push(html);
      return token;
    }

    let s = String(text ?? "");

    s = s.replace(/\\([\\`*_{}[\]()#+\-.!|>~])/g, (_, ch) => stash(escapeHtml(ch)));

    s = s.replace(/`([^`]+)`/g, (_, code) => stash(`<code>${escapeHtml(code)}</code>`));

    s = s.replace(/!\[([^\]]*)\]\(([^)\s]+)(?:\s+"([^"]*)")?\)/g, (match, alt, rawUrl, title) => {
      const safe = sanitizeUrl(rawUrl);
      if (!safe) return escapeHtml(match);
      const titleAttr = title ? ` title="${escapeHtml(title)}"` : "";
      return stash(`<img src="${escapeHtml(safe)}" alt="${escapeHtml(alt)}" loading="lazy"${titleAttr} />`);
    });

    s = s.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+"([^"]*)")?\)/g, (match, label, rawUrl, title) => {
      const safe = sanitizeUrl(rawUrl);
      if (!safe) return escapeHtml(label);
      const external = /^https?:/i.test(safe) ? ' target="_blank" rel="noopener noreferrer"' : "";
      const titleAttr = title ? ` title="${escapeHtml(title)}"` : "";
      return stash(`<a href="${escapeHtml(safe)}"${titleAttr}${external}>${renderInline(label)}</a>`);
    });

    s = escapeHtml(s);

    s = s.replace(/\*\*\*([^*]+)\*\*\*/g, "<strong><em>$1</em></strong>");
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/__([^_]+)__/g, "<strong>$1</strong>");
    s = s.replace(/~~([^~]+)~~/g, "<del>$1</del>");
    s = s.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?;:]|$)/g, "$1<em>$2</em>");
    s = s.replace(/(^|[\s(])_([^_\n]+)_(?=[\s).,!?;:]|$)/g, "$1<em>$2</em>");

    s = s.replace(/\u0000P(\d+)\u0000/g, (_, idx) => placeholders[Number(idx)] ?? "");
    return s;
  }

  function parseTableCells(line) {
    return line.replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
  }

  function parseTableAlignments(line) {
    return parseTableCells(line).map((cell) => {
      const left = cell.startsWith(":");
      const right = cell.endsWith(":");
      if (left && right) return "center";
      if (right) return "right";
      if (left) return "left";
      return "";
    });
  }

  function renderMarkdownWithToc(md) {
    const lines = String(md || "").replace(/\r\n/g, "\n").split("\n");
    const out = [];
    const toc = [];
    const listStack = [];
    let inCode = false;
    let codeLang = "";
    let codeBuf = [];
    let quoteBuf = [];

    function closeListsTo(targetDepth) {
      while (listStack.length > targetDepth) {
        const closed = listStack.pop();
        out.push(`</${closed.tag}>`);
      }
    }

    function flushQuote() {
      if (!quoteBuf.length) return;
      const inner = renderMarkdownWithToc(quoteBuf.join("\n")).html;
      out.push(`<blockquote>${inner}</blockquote>`);
      quoteBuf = [];
    }

    function renderListItem(content) {
      const taskMatch = content.match(/^\[([ xX])\]\s+(.*)$/);
      if (taskMatch) {
        const checked = taskMatch[1].toLowerCase() === "x" ? " checked" : "";
        return `<li class="task-item"><input type="checkbox" disabled${checked} /> ${renderInline(taskMatch[2])}</li>`;
      }
      return `<li>${renderInline(content)}</li>`;
    }

    for (let i = 0; i < lines.length; i += 1) {
      const rawLine = lines[i];
      const fenceMatch = rawLine.trim().match(/^```([a-zA-Z0-9_+-]*)\s*$/);
      if (fenceMatch) {
        flushQuote();
        closeListsTo(0);
        if (inCode) {
          const langAttr = codeLang ? ` class="language-${escapeHtml(codeLang)}"` : "";
          const badge = codeLang ? `<span class="code-lang">${escapeHtml(codeLang)}</span>` : "";
          out.push(
            `<div class="code-block"><div class="code-block-head">${badge}<button type="button" class="code-copy-btn" data-copy-code>Copy</button></div><pre><code${langAttr}>${escapeHtml(codeBuf.join("\n"))}</code></pre></div>`
          );
          codeBuf = [];
          codeLang = "";
          inCode = false;
        } else {
          inCode = true;
          codeLang = fenceMatch[1] || "";
        }
        continue;
      }
      if (inCode) {
        codeBuf.push(rawLine);
        continue;
      }

      const trimmed = rawLine.trim();
      if (trimmed.startsWith(">")) {
        closeListsTo(0);
        quoteBuf.push(trimmed.replace(/^>\s?/, ""));
        continue;
      }
      flushQuote();

      if (!trimmed) {
        let nextIdx = i + 1;
        while (nextIdx < lines.length && !lines[nextIdx].trim()) nextIdx += 1;
        const nextTrim = (lines[nextIdx] || "").trim();
        const topTag = listStack.length ? listStack[listStack.length - 1].tag : null;
        const continuesOl = topTag === "ol" && /^\d+[.)]\s+/.test(nextTrim);
        const continuesUl = topTag === "ul" && /^[-*+]\s+/.test(nextTrim);
        if (!continuesOl && !continuesUl) {
          closeListsTo(0);
        }
        continue;
      }

      if (trimmed.startsWith("|") && i + 1 < lines.length && /^\|?[\s:-]+(?:\|[\s:-]+)+\|?$/.test(lines[i + 1].trim())) {
        closeListsTo(0);
        const headers = parseTableCells(trimmed);
        const aligns = parseTableAlignments(lines[i + 1].trim());
        const bodyRows = [];
        i += 2;
        while (i < lines.length && lines[i].trim().startsWith("|")) {
          bodyRows.push(parseTableCells(lines[i].trim()));
          i += 1;
        }
        i -= 1;
        const thead = headers
          .map((h, idx) => `<th${aligns[idx] ? ` style="text-align:${aligns[idx]}"` : ""}>${renderInline(h)}</th>`)
          .join("");
        const tbody = bodyRows
          .map((row) => `<tr>${row.map((c, idx) => `<td${aligns[idx] ? ` style="text-align:${aligns[idx]}"` : ""}>${renderInline(c)}</td>`).join("")}</tr>`)
          .join("");
        out.push(`<div class="table-wrap"><table><thead><tr>${thead}</tr></thead><tbody>${tbody}</tbody></table></div>`);
        continue;
      }

      if (/^(?:---+|\*\*\*+|___+)$/.test(trimmed)) {
        closeListsTo(0);
        out.push("<hr />");
        continue;
      }

      const headingMatch = trimmed.match(/^(#{1,6})\s+(.*)$/);
      if (headingMatch) {
        closeListsTo(0);
        const level = headingMatch[1].length;
        const rawText = headingMatch[2].trim();
        const id = `h-${slugify(rawText)}-${toc.length}`;
        if (level >= 2 && level <= 4) toc.push({ id, text: rawText, level });
        out.push(`<h${level} id="${id}">${renderInline(rawText)}</h${level}>`);
        continue;
      }

      const listMatch = rawLine.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
      if (listMatch) {
        const indent = Math.floor(listMatch[1].replace(/\t/g, "  ").length / 2);
        const tag = /^\d/.test(listMatch[2]) ? "ol" : "ul";
        const content = listMatch[3];
        while (listStack.length > indent + 1) {
          out.push(`</${listStack.pop().tag}>`);
        }
        const top = listStack[listStack.length - 1];
        if (listStack.length === indent + 1 && top.tag !== tag) {
          out.push(`</${listStack.pop().tag}>`);
        }
        while (listStack.length <= indent) {
          listStack.push({ tag, indent: listStack.length });
          out.push(`<${tag}>`);
        }
        out.push(renderListItem(content));
        continue;
      }

      closeListsTo(0);
      out.push(`<p>${renderInline(trimmed)}</p>`);
    }

    if (inCode) {
      out.push(`<div class="code-block"><pre><code>${escapeHtml(codeBuf.join("\n"))}</code></pre></div>`);
    }
    flushQuote();
    closeListsTo(0);
    return { html: out.join("\n"), toc };
  }

  function highlightText(text, ranges) {
    const src = String(text ?? "");
    if (!Array.isArray(ranges) || ranges.length === 0) return escapeHtml(src);
    let html = "";
    let cursor = 0;
    for (const pair of ranges) {
      const start = Math.max(cursor, Math.min(src.length, Number(pair[0] || 0)));
      const end = Math.max(start, Math.min(src.length, Number(pair[1] || 0)));
      if (start > cursor) html += escapeHtml(src.slice(cursor, start));
      if (end > start) html += `<mark>${escapeHtml(src.slice(start, end))}</mark>`;
      cursor = end;
    }
    if (cursor < src.length) html += escapeHtml(src.slice(cursor));
    return html;
  }

  const api = { escapeHtml, slugify, sanitizeUrl, renderInline, renderMarkdownWithToc, highlightText };
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (global) {
    global.RecallMarkdown = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
