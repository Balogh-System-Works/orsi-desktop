"use strict";
// Formatted replies. parse() turns Markdown into plain data and draw() builds elements from it.
// Nothing is ever read as HTML, and a picture in a reply is never fetched, like in the window.
const Markdown = (() => {
  const DEPTH = 12, LONG = 20000;
  const ITEM = /^( *)([-*+]|\d{1,9}[.)])(?:( +)(.*)|)$/;
  const RULE = /^ {0,3}(?:(?:\* *){3,}|(?:- *){3,}|(?:_ *){3,})$/;
  const HEADING = /^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$/;
  const TABLE = /^ *\|? *:?-+:? *(?:\| *:?-+:? *)*\|? *$/;

  // The same split as the window, so that code colors belong to the right block.
  function split(text) {
    const parts = [], opening = /^[ \t]*(`{3,}|~{3,})([^\r\n]*)(?:\r?\n|$)/gm;
    let at = 0, found;
    while ((opening.lastIndex = at, found = opening.exec(text))) {
      const before = text.slice(at, found.index).replace(/[\r\n]+$/, ""), start = found.index + found[0].length;
      if (before) parts.push({ text: before });
      const language = found[2].trim() || "Code";
      const closing = new RegExp("^[ \\t]*" + found[1][0] + "{" + found[1].length + ",}[ \\t]*(?:\\r?\\n|$)", "gm");
      closing.lastIndex = start;
      const end = start <= text.length ? closing.exec(text) : null;
      if (!end) { parts.push({ code: text.slice(start), language, open: true }); return parts; }
      parts.push({ code: text.slice(start, end.index).replace(/[\r\n]+$/, ""), language, open: false });
      at = end.index + end[0].length;
      if (at >= text.length) return parts;
    }
    const after = text.slice(at).replace(/^[\r\n]+/, "");
    if (after) parts.push({ text: after });
    return parts;
  }

  function address(value) {
    // Only websites. Never a file, a script or an address that carries a name and password.
    const found = /^(https?):\/\/([^\s\/?#]+)([^\s]*)$/i.exec(value);
    return found && found[2].indexOf("@") < 0 && !/[\\<>"]/.test(value) ? value : null;
  }

  // Part of a word in any language, so that an underscore inside a name stays an underscore.
  const letter = c => !!c && (/\w/.test(c) || c > "\u00bf" && !/[\s\u2000-\u206f\u3000-\u303f]/.test(c));

  function inline(text, depth) {
    const out = [], dead = {};
    let plain = "", at = 0;
    const add = node => { if (plain) out.push({ text: plain }); plain = ""; if (node) out.push(node); };
    if (depth > DEPTH || text.length > LONG) return [{ text }];
    while (at < text.length) {
      const c = text[at], rest = () => text.slice(at);
      if (c === "\\" && /[!-\/:-@\[-`{-~]/.test(text[at + 1] || "")) { plain += text[at + 1]; at += 2; continue; }
      if (c === "\n") { plain = plain.replace(/ +$/, ""); plain += " "; at++; continue; }
      if (c === "\u0000") { add({ line: true }); at++; continue; }
      if (c === "`") {
        const ticks = /^`+/.exec(rest())[0], key = "`" + ticks.length;
        let end = dead[key] ? -1 : text.indexOf(ticks, at + ticks.length);
        while (end >= 0 && (text[end + ticks.length] === "`" || text[end - 1] === "`"))
          end = text.indexOf(ticks, end + /^`+/.exec(text.slice(end))[0].length);
        if (end >= 0) {
          const code = text.slice(at + ticks.length, end).replace(/[\n\u0000]/g, " ");
          add({ code: /^ .*[^ ].* $/.test(code) ? code.slice(1, -1) : code });
          at = end + ticks.length;
          continue;
        }
        dead[key] = true; plain += ticks; at += ticks.length; continue;
      }
      if (c === "[" || c === "!" && text[at + 1] === "[") {
        const found = /^!?\[((?:[^\[\]\\]|\\.|\[[^\[\]]*\]){0,1000})\]\(\s*<?([^\s<>()]*(?:\([^\s()]*\)[^\s<>()]*)*)>?(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)/.exec(rest().slice(0, 4000));
        if (found) {
          const link = address(found[2]);
          if (c === "!") add({ text: "[Image]" });
          else if (link) add({ link, nodes: inline(found[1], depth + 1) });
          else for (const node of inline(found[1], depth + 1)) add(node);
          at += found[0].length; continue;
        }
      }
      if (c === "<" || (c === "h" || c === "H") && !/\w/.test(text[at - 1] || "")) {
        const found = (c === "<" ? /^<(https?:\/\/[^\s<>]+)>/i : /^(https?:\/\/[^\s<>\u0000]+)/i).exec(rest().slice(0, 4000));
        if (found) {
          let link = found[1], used = found[0].length;
          if (c !== "<") {
            link = link.replace(/[?!.,:*_~'"]+$/, "");
            while (/\)$/.test(link) && link.split(")").length > link.split("(").length) link = link.slice(0, -1);
            used = link.length;
          }
          if (address(link)) { add({ link, nodes: [{ text: link }] }); at += used; continue; }
        }
      }
      if (c === "*" || c === "_" || c === "~") {
        const run = /^(\*+|_+|~+)/.exec(rest())[0], after = text[at + run.length] || " ";
        const opens = !/[\s\u0000]/.test(after) && !(c === "_" && letter(text[at - 1]));
        const size = c === "~" ? (run.length <= 2 ? run.length : 0) : Math.min(run.length, 3);
        let done = false;
        for (const width of c === "~" ? [size] : size === 3 ? [3, 2, 1] : size === 2 ? [2, 1] : [1]) {
          const mark = c.repeat(width);
          if (!opens || !width || dead[mark]) continue;
          let end = at + width;
          while ((end = text.indexOf(mark, end)) >= 0) {
            const stop = /^(.)\1*/.exec(text.slice(end, end + 8))[0].length;
            const closes = !/[\s\u0000]/.test(text[end - 1]) && text[end - 1] !== "\\" && end > at + width
              && (c !== "_" || !letter(text[end + stop])) && (stop === width || stop >= 3 && width < 3);
            if (closes) break;
            end += stop;
          }
          if (end < 0) { dead[mark] = true; continue; }
          // In "**a *b***" the inner mark closes first.
          const stop = /^(.)\1*/.exec(text.slice(end, end + 8))[0].length;
          if (stop > width && width < 3) end += stop - width;
          const nodes = inline(text.slice(at + width, end), depth + 1);
          add(c === "~" ? { strike: nodes } : width === 3 ? { strong: [{ em: nodes }] } : width === 2 ? { strong: nodes } : { em: nodes });
          at = end + width; done = true; break;
        }
        if (!done) { plain += run; at += run.length; }
        continue;
      }
      plain += c; at++;
    }
    add();
    return out;
  }

  function cells(line) {
    const out = [];
    let cell = "", code = false;
    line = line.trim().replace(/^\|/, "");
    for (let at = 0; at < line.length; at++) {
      if (line[at] === "\\" && line[at + 1] === "|") { cell += "|"; at++; continue; }
      if (line[at] === "`") code = !code;
      if (line[at] === "|" && !code) { out.push(cell); cell = ""; } else cell += line[at];
    }
    if (cell.trim()) out.push(cell);
    return out.map(value => value.trim());
  }

  function begins(line) {
    return HEADING.test(line) || RULE.test(line) || /^ {0,3}>/.test(line) || /^ {0,3}(?:[-*+]|1[.)]) +\S/.test(line);
  }

  function blocks(lines, depth) {
    const out = [];
    let at = 0;
    while (at < lines.length) {
      const line = lines[at];
      let found;
      if (!line.trim()) { at++; continue; }
      if ((found = HEADING.exec(line))) { out.push({ heading: found[1].length, nodes: inline(found[2] || "", 0) }); at++; continue; }
      if (RULE.test(line)) { out.push({ rule: true }); at++; continue; }
      if (depth < DEPTH && /^ {0,3}>/.test(line)) {
        const quote = [];
        while (at < lines.length && lines[at].trim() && (/^ {0,3}>/.test(lines[at]) || !begins(lines[at])))
          quote.push(lines[at++].replace(/^ {0,3}> ?/, ""));
        out.push({ quote: blocks(quote, depth + 1) });
        continue;
      }
      if (depth < DEPTH && (found = ITEM.exec(line))) {
        const ordered = /\d/.test(found[2]), sign = found[2].slice(-1), base = found[1].length;
        const list = { list: [], start: ordered ? parseInt(found[2], 10) : null };
        let loose = false;
        while (at < lines.length && (found = ITEM.exec(lines[at])) && found[1].length < base + 2
               && found[2].slice(-1) === sign && !RULE.test(lines[at])) {
          const inset = found[1].length + found[2].length + (found[3] && found[3].length < 5 ? found[3].length : 1);
          const item = [found[4] || ""];
          let empty = false;
          for (at++; at < lines.length; at++) {
            const next = lines[at], indent = /^ */.exec(next)[0].length;
            if (!next.trim()) { empty = true; item.push(""); continue; }
            // Replies often indent nested points less than the text above them.
            if (indent >= Math.min(inset, found[1].length + 2)) { if (empty) loose = true; empty = false; item.push(next.slice(Math.min(indent, inset))); continue; }
            if (empty || begins(next) || ITEM.test(next)) break;
            item.push(next);
          }
          if (empty && at < lines.length && (ITEM.exec(lines[at]) || ["", "", ""])[2].slice(-1) === sign) loose = true;
          const task = /^\[([ xX])\] +/.exec(item[0]);
          if (task) item[0] = item[0].slice(task[0].length);
          list.list.push({ task: task ? task[1] !== " " : null, blocks: blocks(item, depth + 1) });
        }
        list.loose = loose;
        out.push(list);
        continue;
      }
      if (line.indexOf("|") >= 0 && at + 1 < lines.length && lines[at + 1].indexOf("-") >= 0 && TABLE.test(lines[at + 1])
          && cells(line).length === cells(lines[at + 1]).length) {
        const align = cells(lines[at + 1]).map(cell => /^:.*:$/.test(cell) ? "center" : /:$/.test(cell) ? "right" : "left");
        const rows = [], head = cells(line).map(cell => inline(cell, 0));
        for (at += 2; at < lines.length && lines[at].trim() && !begins(lines[at]); at++) {
          const row = cells(lines[at]);
          rows.push(align.map((_, index) => inline(row[index] || "", 0)));
        }
        out.push({ table: rows, head, align });
        continue;
      }
      const paragraph = [line.trimStart()];
      let level = 0;
      for (at++; at < lines.length && lines[at].trim(); at++) {
        found = /^ {0,3}(=+|-+) *$/.exec(lines[at]);
        if (found) { level = found[1][0] === "=" ? 1 : 2; at++; break; }
        if (begins(lines[at])) break;
        paragraph.push(lines[at].trimStart());
      }
      const nodes = inline(paragraph.join("\n").trimEnd().replace(/(?: {2,}|\\)\n/g, "\u0000"), 0);
      out.push(level ? { heading: level, nodes } : { nodes });
    }
    return out;
  }

  function parse(text) {
    return split(text).map(part => part.code !== undefined ? part :
      { blocks: blocks(part.text.replace(/\u0000/g, "").replace(/\t/g, "    ").split(/\r?\n/), 0) });
  }

  const make = (name, kind, text) => {
    const element = document.createElement(name);
    if (kind) element.className = kind;
    if (text !== undefined) element.textContent = text;
    return element;
  };

  function words(parent, nodes) {
    for (const node of nodes) {
      if (node.text !== undefined) parent.append(node.text);
      else if (node.line) parent.append(make("br"));
      else if (node.code !== undefined) parent.append(make("code", "", node.code));
      else if (node.link) {
        const link = make("a");
        link.href = node.link; link.target = "_blank"; link.rel = "noopener noreferrer";
        parent.append(words(link, node.nodes));
      } else if (node.strong) parent.append(words(make("strong"), node.strong));
      else if (node.em) parent.append(words(make("em"), node.em));
      else parent.append(words(make("s"), node.strike));
    }
    return parent;
  }

  function structure(parent, items, tight) {
    for (const item of items) {
      if (item.heading) parent.append(words(make("h" + Math.min(6, item.heading + 1), "level-" + item.heading), item.nodes));
      else if (item.rule) parent.append(make("hr"));
      else if (item.quote) parent.append(structure(make("blockquote"), item.quote));
      else if (item.list) {
        const list = make(item.start === null ? "ul" : "ol");
        if (item.start !== null) list.start = item.start;
        for (const entry of item.list) {
          const row = make("li", entry.task === null ? "" : "task");
          if (entry.task !== null) {
            const box = make("input");
            box.type = "checkbox"; box.checked = entry.task; box.disabled = true;
            row.append(box);
          }
          list.append(structure(row, entry.blocks, !item.loose));
        }
        parent.append(list);
      } else if (item.table) {
        const frame = make("div", "table"), table = make("table"), head = make("tr"), body = make("tbody"), top = make("thead");
        frame.tabIndex = 0;
        item.head.forEach((cell, index) => head.append(words(make("th", item.align[index]), cell)));
        for (const values of item.table) {
          const row = make("tr");
          values.forEach((cell, index) => row.append(words(make("td", item.align[index]), cell)));
          body.append(row);
        }
        top.append(head); table.append(top, body); frame.append(table); parent.append(frame);
      } else words(tight ? parent : parent.appendChild(make("p")), item.nodes);
    }
    return parent;
  }

  function code(part, runs, copy) {
    const block = make("figure", "code"), top = make("figcaption"), body = make("pre"), text = make("code");
    top.append(make("span", "", part.language + (part.open ? " · Incomplete" : "")), copy(part.code, "Copy code"));
    let at = 0;
    for (const [length, color, look] of runs || []) {
      const run = make("span", look, part.code.slice(at, at + length));
      if (/^[0-9a-f]{6}$/.test(color)) run.style.color = "#" + color;
      text.append(run);
      at += length;
    }
    text.append(part.code.slice(at));
    body.tabIndex = 0; body.append(text); block.append(top, body);
    return block;
  }

  // copy(text, label) makes the copy button. colors come from O.R.S.I., one list for each code block.
  function draw(parent, text, copy, colors) {
    let number = 0;
    for (const part of parse(text)) {
      if (part.code !== undefined) parent.append(code(part, (colors || [])[number++], copy));
      else structure(parent, part.blocks);
    }
    return parent;
  }
  return { parse, draw };
})();
