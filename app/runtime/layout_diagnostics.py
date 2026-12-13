"""Read-only, viewport-local hints. Run once per approved browser capture."""

import json


def layout_diagnostics(page):
    """Keep page-defined JS hooks out of measurements and the evidence shape."""
    from playwright.sync_api import Error as BrowserError

    try:
        session = page.context.new_cdp_session(page)
        try:
            frame = session.send("Page.getFrameTree")["frameTree"]["frame"]
            world = session.send("Page.createIsolatedWorld", {"frameId": frame["id"]})
            response = session.send("Runtime.evaluate", {
                "contextId": world["executionContextId"], "expression": f"({LAYOUT_DIAGNOSTICS})()",
                "returnByValue": True, "timeout": 150,
            })
            hints = response["result"].get("value")
            if isinstance(hints, dict) and len(json.dumps(hints)) <= 4096:
                return hints
        finally:
            session.detach()
    except BrowserError:
        pass
    # Navigation, a timeout or an unsupported browser is not a clean scan.
    return {"unavailable": True}


# Keep the expression with the worker's Python package on portable installations.
LAYOUT_DIAGNOSTICS = r"""() => {
    const deadline = performance.now() + 40;
    const region = {x:Math.round(scrollX), y:Math.round(scrollY), width:innerWidth, height:innerHeight};
    const findings = [], recent = [], headings = [];
    const result = {region, findings, truncated:false};
    let skipped = false;
    const transient = 'dialog,[popover],[role="dialog"],[role="tooltip"],[role="menu"],[aria-modal="true"]';
    const excluded = transient + ',[hidden],[inert],[aria-hidden="true"],details:not([open]),' +
        'input,textarea,select,option,[contenteditable],[role="textbox"],script,style,svg,canvas,pre,code';
    const heading = 'h1,h2,h3,h4,h5,h6,[role="heading"]';
    const control = 'button,a[href],[role="button"],input[type="submit"],input[type="button"]';
    const visible = r => r.width > 2 && r.height > 2 && r.right > 0 && r.bottom > 0 &&
        r.left < innerWidth && r.top < innerHeight;
    const inside = r => r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight;
    const rendered = e => e.checkVisibility({opacityProperty:true,visibilityProperty:true,contentVisibilityAuto:true});
    function identity(e) {
        const name = e.id || e.classList.item(0);
        return e.localName.slice(0,20) + (name && /^[a-zA-Z_-][\w-]{0,31}$/.test(name) ?
            (e.id ? '#' : '.') + name : '');
    }
    function full() {
        if (findings.length >= 5 || performance.now() >= deadline) result.truncated = true;
        return result.truncated;
    }
    function report(category, e, r, detail, measures) {
        if (full()) return;
        findings.push({category, status:'advisory', element:identity(e),
            width_px:Math.round(r.width), height_px:Math.round(r.height), detail, ...measures});
    }
    // Count only unrelated interceptors. A control's own text, icon or nested
    // span is a hit. Floating menus and modal surfaces intentionally take focus.
    function obstruction(e, r, isHeading) {
        if (!inside(r) || r.width < 64 || r.height < 18 || getComputedStyle(e).pointerEvents === 'none') return;
        const hits = new Map();
        for (const x of [.1,.3,.5,.7,.9]) for (const y of [.25,.5,.75]) {
            const hit = document.elementFromPoint(r.left+x*r.width, r.top+y*r.height);
            if (!hit || e.contains(hit) || hit.contains(e) || hit.closest(transient)) continue;
            if (isHeading) {
                const s = getComputedStyle(hit);
                if (!['absolute','fixed','sticky'].includes(s.position) ||
                    s.backgroundColor === 'rgba(0, 0, 0, 0)' || !rendered(hit)) continue;
            }
            hits.set(hit, (hits.get(hit) || 0) + 1);
        }
        for (const [other, count] of hits) {
            if (count < 5) continue;
            report(isHeading ? 'heading_obstruction' : 'control_obstruction', e, r,
                isHeading ? 'Positioned content may cover heading text.' : 'Another element intercepts control hit tests.',
                {other:identity(other), intercepted:count, samples:15});
            break;
        }
    }
    function wrapping(node, e, r, s, text, lines) {
        const size = parseFloat(s.fontSize);
        if (text.length < 60 || lines.length < 5 || text.length / lines.length > 15 ||
            size < 12 || size > 24 || r.width > 10 * size || s.whiteSpace !== 'normal' ||
            !e.matches('p,div,article,section,li,blockquote,dd') || e.closest(heading + ',' + control)) return;
        // A short final line alone is normal. Sample actual word positions,
        // including the first word on the next line, to count short lines.
        const word = document.createRange(), counts = new Map();
        let sampled = 0;
        for (const match of node.data.matchAll(/\S+/g)) {
            if (++sampled > 48 || full()) break;
            word.setStart(node, match.index);
            word.setEnd(node, match.index+1);
            const top = Math.round(word.getBoundingClientRect().top);
            const line = counts.get(top) || {words:0, start:match.index};
            line.words++;
            line.end = match.index + match[0].length;
            counts.set(top, line);
        }
        const complete = [...counts.values()].slice(0,-1);
        const short = complete.filter(l => l.words <= 2 || l.end-l.start <= 13).length;
        if (short < 4 || short < complete.length * .65) return;
        const first = lines[0];
        const excerpt = inside(first) && document.elementFromPoint(first.left+first.width/2, first.top+first.height/2) === e
            ? node.data.slice(complete[0].start, complete[0].end).slice(0,40) : undefined;
        report('narrow_text_layout', e, r, 'Body copy repeatedly wraps into unusually short lines.',
            {excerpt, text_length:text.length, line_count:lines.length, short_lines:short, sampled_lines:complete.length});
    }
    function inspectText(node, e, r) {
        const s = getComputedStyle(e);
        if (s.writingMode !== 'horizontal-tb' || s.color === 'rgba(0, 0, 0, 0)' ||
            s.webkitTextSecurity !== 'none' || s.textOverflow === 'ellipsis' || s.webkitLineClamp !== 'none') return;
        const range = document.createRange();
        range.selectNodeContents(node);
        const lines = Array.from(range.getClientRects()).filter(line => line.width > 2);
        if (!lines.length || !lines.some(visible)) return;
        // Check the text itself against nearby clipping boxes, not overflow
        // caused by an image, intentional scroll area or clamped paragraph.
        for (let box=e, depth=0; box && depth<4 && box!==document.body; box=box.parentElement, depth++) {
            const style = getComputedStyle(box);
            if (style.textOverflow === 'ellipsis' || style.webkitLineClamp !== 'none') return;
            if (!/(hidden|clip)/.test(style.overflow) || style.display === 'inline') continue;
            if (!box.clientWidth || !box.clientHeight) return;
            const bounds = box.getBoundingClientRect();
            const x = bounds.left + box.clientLeft, y = bounds.top + box.clientTop;
            const right = x + box.clientWidth, bottom = y + box.clientHeight;
            if (!lines.some(l => l.right>x && l.left<right && l.bottom>y && l.top<bottom)) return;
            const dx = /hidden|clip/.test(style.overflowX) ?
                Math.max(0,...lines.map(l => Math.max(x-l.left,l.right-right))) : 0;
            const dy = /hidden|clip/.test(style.overflowY) ?
                Math.max(0,...lines.map(l => Math.max(y-l.top,l.bottom-bottom))) : 0;
            if (Math.max(dx,dy) > 4) {
                report('text_clipping', box, bounds, 'Rendered text extends past a clipping edge.',
                    {horizontal_px:Math.round(dx), vertical_px:Math.round(dy)});
                return;
            }
        }
        wrapping(node, e, r, s, node.data.trim().replace(/\s+/g,' '), lines);
        // A sliding window of line boxes avoids comparing every pair of nodes.
        for (const line of lines.filter(visible).slice(0,8)) {
            const current = {e, line, overlap:false};
            for (const prior of recent) {
                if (prior.e.contains(e) || e.contains(prior.e)) continue;
                const p = prior.line;
                const w = Math.min(line.right,p.right,innerWidth)-Math.max(line.left,p.left,0);
                const h = Math.min(line.bottom,p.bottom,innerHeight)-Math.max(line.top,p.top,0);
                if (w < 10 || h < .5*Math.min(line.height,p.height)) continue;
                current.overlap = prior.overlap = true;
                report('text_overlap', e, line, 'Unrelated text line boxes overlap.',
                    {other:identity(prior.e), overlap_width_px:Math.round(w), overlap_height_px:Math.round(h)});
                break;
            }
            if (e.closest(heading) && headings.length < 8) headings.push(current);
            recent.push(current);
            if (recent.length > 32) recent.shift();
            if (current.overlap || full()) break;
        }
    }
    const walk = document.createTreeWalker(document.body || document.documentElement,
        NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    let visited=0, texts=0, controls=0, node;
    while ((node=walk.nextNode()) && !full()) {
        if (++visited > 1200) { result.truncated=true; break; }
        const text = node.nodeType === Node.TEXT_NODE;
        const e = text ? node.parentElement : node;
        if (text && e.matches('script,style,noscript,textarea')) continue;
        if (text && node.length > 1024) { skipped=true; continue; }
        if (text && !/\S/.test(node.data)) continue;
        if (!text && (!e.matches(control) || e.matches(':disabled,[aria-disabled="true"]'))) continue;
        const r = e.getBoundingClientRect();
        if (!visible(r) || !rendered(e) || (text ? e.closest(excluded) : e.closest(transient + ',[inert],[aria-hidden="true"]'))) continue;
        if (text) {
            if (++texts > 96) { result.truncated=true; break; }
            inspectText(node, e, r);
        } else if (++controls <= 32) obstruction(e, r, false);
    }
    for (const item of headings) {
        if (full()) break;
        if (!item.overlap) obstruction(item.e, item.line, true);
    }
    if (skipped || controls > 32) result.truncated = true;
    return result;
}"""
