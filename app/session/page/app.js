"use strict";
// A phone's view of the Desktop threads. The computer does the work and keeps everything.
// Text from O.R.S.I. is only ever added as text, never as HTML.
const $ = id => document.getElementById(id);
const threads = new Map();
const mine = new Set();       // Guidance typed on this page. Unread text returns to its message box.
const returned = new Set();
const drafts = new Map();     // Unsent text of the threads that are not open.
const trays = new Map();      // And their unsent files.
const adding = new Map();     // Text on its way to a run.
const seen = new Map();       // The latest run this page knows of in each thread.
const told = new Map();       // What O.R.S.I. did in the turns that this page watched, by thread and turn.
const drawn = new Map();      // Messages already on screen, so an update only draws what changed.
const pictures = new Map();   // Small pictures already loaded, as addresses inside this page.
const HOME = "new", STEPS = 40;
let generation = null, stream = null, cursor = null, hidden = 0, dropped = false, skew = 0, settings = {};
let open = HOME, items = [], older = null, shown = 0, live = null, stuck = true;
let pending = null, sending = null, sent = null, files = [], take = null, talking = null;

function make(name, kind, text) {
  const element = document.createElement(name);
  if (kind) element.className = kind;
  if (text !== undefined) element.textContent = text;
  return element;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", "#i-" + name);
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  return svg;
}

// Put elements in order without moving the ones that are already in place.
function place(parent, nodes) {
  nodes.forEach((node, at) => { if (parent.children[at] !== node) parent.insertBefore(node, parent.children[at] || null); });
  while (parent.children.length > nodes.length) parent.lastElementChild.remove();
}

let noticed = null;
function notice(text, brief) {
  clearTimeout(noticed);
  $("notice").textContent = text || "";
  $("notice").hidden = !text;
  if (brief) noticed = setTimeout(notice, 5000);
}

function problem(result) {
  const error = new Error(result && result.message || "That didn't work.");
  error.code = result && result.error;  // Without one, something between this page and O.R.S.I. answered.
  return error;
}

async function request(path, options) {
  const response = await fetch(path, { credentials: "same-origin", ...options });
  if (response.ok) return response;
  const error = problem(await response.json().catch(() => null));
  error.wait = response.headers.get("Retry-After");
  throw error;
}

async function call(path, values) {
  const options = values === undefined ? {} :
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(values) };
  return (await request(path, options)).json();
}

const about = (id, rest) => `/api/threads/${encodeURIComponent(id)}/${rest}`;

function signedOut() {
  if (stream) stream.close();
  for (const file of [...files, ...[...trays.values()].flat()]) discard(file);
  for (const message of [sending, sent]) if (message) forget(message.files);
  wanted = null; picking = null;
  stream = null; cursor = null; generation = null; pending = null; sending = null; sent = null; settings = {};
  shown++;
  for (const address of pictures.values()) URL.revokeObjectURL(address);
  for (const kept of [threads, mine, returned, drafts, trays, adding, seen, told, pictures]) kept.clear();
  dropTake(); hangUp();
  leave();
  $("text").value = ""; $("find").value = "";
  drawer(false);
  for (const id of ["settings", "viewer"]) if ($(id).open) $(id).close();
  for (const id of ["threads", "choices", "greeting", "operation", "resource", "preview"]) $(id).textContent = "";
  $("review").dataset.approval = "";
  history.replaceState(null, "");
  document.title = "O.R.S.I.";
  $("app").hidden = true; $("sign-in").hidden = false;
}

function failed(error) {
  if (error.code === "refused") return signedOut();
  dropped = !error.code;
  notice(error.code ? error.message : "No connection to O.R.S.I.", !!error.code);
  if (error.code === "stale" || error.code === "gap") load().catch(() => {});
}

async function load() {
  const snapshot = await call("/api/snapshot");
  generation = snapshot.generation; settings = snapshot.settings;
  skew = snapshot.now - Date.now() / 1000;
  threads.clear();
  for (const thread of snapshot.threads) { threads.set(thread.thread_id, thread); guided(thread); }
  if (sent) sent.known = true;
  follow(snapshot.cursor);
  if ($("app").hidden) {  // Just signed in or reloaded. Return to the thread that was open.
    $("sign-in").hidden = true; $("app").hidden = false;
    open = HOME;
    const last = history.state && history.state.open;
    if (threads.has(last)) return show(last);
  }
  if (open !== HOME && threads.has(open)) return show(open);
  if (open !== HOME) home(); else render();
}

function follow(from) {
  if (stream) stream.close();
  cursor = from;
  const source = stream = new EventSource("/api/events?cursor=" + encodeURIComponent(from));
  const on = (kind, act) => source.addEventListener(kind, event => {
    if (stream !== source) return;
    if (event.lastEventId) cursor = event.lastEventId;
    act(JSON.parse(event.data));
  });
  on("settings", values => { settings = values; render(); });
  on("thread", thread => {
    const before = threads.get(thread.thread_id);
    const same = before && before.run && thread.run && before.run.run_id === thread.run.run_id;
    // The ID of the message is gone again just before the run ends, but it is needed to find the answer.
    if (same) thread.run.turn_id = thread.run.turn_id || before.run.turn_id;
    threads.set(thread.thread_id, { ...thread, partial_text: same ? before.partial_text : "", steps: same ? before.steps : [] });
    if (thread.run) seen.set(thread.thread_id, thread.run.run_id);
    if (sent && sent.run_id === seen.get(sent.thread_id)) {
      sent.known = true;
      if (thread.run && thread.run.run_id === sent.run_id) sent.turn_id = thread.run.turn_id || sent.turn_id;
    }
    if (before && before.run && before.run.turn_id && !same)
      told.set(thread.thread_id + " " + before.run.turn_id, { steps: before.steps, seconds: now() - before.run.started_at });
    guided(thread);
    if (joined()) return;
    // Reload once a message is saved and again when its run ends.
    const saved = same && !before.run.turn_id && thread.run.turn_id;
    if (open === thread.thread_id && before && (saved || before.run && !same)) show(open).catch(failed);
    else render();
  });
  on("text", part => {
    const thread = threads.get(part.thread_id);
    if (!thread) return;
    thread.partial_text = part.replace !== undefined ? part.replace : (thread.partial_text || "") + part.append;
    if (open === part.thread_id) soon();
  });
  on("step", step => {
    const thread = threads.get(step.thread_id);
    if (!thread || !thread.run || thread.run.run_id !== step.run_id) return;
    thread.steps = [...thread.steps, step].slice(-STEPS);
    if (open === step.thread_id) soon();
  });
  on("removed", gone => { threads.delete(gone.thread_id); if (open === gone.thread_id) home(); else render(); });
  on("signed_out", () => { signedOut(); notice("Signed out. O.R.S.I. may be locked or closing on the computer."); });
  on("closed", () => { signedOut(); notice("O.R.S.I. is locked or closing. Unlock it on the computer."); });
  on("gap", () => load().catch(failed));
  source.onopen = () => { if (dropped) notice(""); dropped = false; };
  source.onerror = () => {
    if (stream !== source) return;
    dropped = true;
    if (source.readyState !== EventSource.CLOSED) return notice("Reconnecting…");
    stream = null;  // Refused. A snapshot tells whether to sign in or to catch up.
    setTimeout(retry, 2000);
  };
}

function retry() {
  if (stream || $("app").hidden || document.hidden) return;
  load().catch(error => { failed(error); setTimeout(retry, 4000); });
}

// A phone stops the connection of a page in the background, often without telling it.
document.addEventListener("visibilitychange", () => {
  if (document.hidden) { hidden = Date.now(); return; }
  if ($("app").hidden) return;
  if (!stream) retry();
  else if (Date.now() - hidden > 3000) follow(cursor);
});
addEventListener("online", retry);

// Moving between home and the threads.

function leave() {
  if (live) live.frame.stop("");
  live = null; items = []; older = null; stuck = true;
  if (take && take.thread !== open) dropTake();
  drawn.clear();
  for (const id of ["messages", "added", "work"]) $(id).replaceChildren();
}

function turnTo(id) {
  if (open === id) return;
  drafts.set(open, $("text").value);
  trays.set(open, files);
  open = id;
  $("text").value = drafts.get(id) || "";
  files = trays.get(id) || [];
  drafts.delete(id); trays.delete(id);
  leave(); grow();
}

// A first message shows at once, before the computer has opened a thread for it.
const leaving = () => !!sending && sending.from === HOME && !sending.left;
const atHome = () => open === HOME && !leaving();

function home() {
  shown++;
  if (sending && sending.from === HOME) sending.left = true;
  if (history.state && history.state.open) history.replaceState(null, "");
  turnTo(HOME); render();
  $("scroll").scrollTop = 0;
}

const same = (one, other) => one.turn_id === other.turn_id && one.role === other.role && one.at === other.at;

async function show(id) {
  const turn = ++shown, listed = history.state && history.state.open;
  if (listed !== id) history[open === HOME ? "pushState" : "replaceState"]({ open: id }, "");
  if (open !== id) { turnTo(id); render(); }
  let page;
  // The old text stays until the saved message can take its place.
  try { page = await call(about(id, "messages")); } catch (error) { render(); throw error; }
  if (turn !== shown || open !== id) return;
  // Keep earlier messages that are already on screen, so reading them is not interrupted.
  const first = page.messages.length ? items.findIndex(item => same(item, page.messages[0])) : -1;
  if (first > 0) { items = [...items.slice(0, first), ...page.messages]; if (older) older = page.next_cursor; }
  else { items = page.messages; older = page.next_cursor; }
  if (sent && sent.thread_id === id) handOver(sent);
  ended(id);
  render();
}

// The previews of sent pictures stay on screen as the saved ones.
function handOver(message) {
  const saved = items.find(item => item.role === "user" && item.turn_id && item.turn_id === message.turn_id);
  for (const image of saved ? saved.images : []) {
    const file = message.files.find(other => other.preview && other.name === image.name);
    if (!file || pictures.has(image.id)) continue;
    pictures.set(image.id, file.preview);
    file.preview = null;
  }
}

async function earlier() {
  const id = open;
  $("earlier").disabled = true;
  try {
    let found = [];
    while (older && !found.length) {
      const page = await call(about(id, "messages?cursor=" + encodeURIComponent(older)));
      if (open !== id) return;
      found = page.messages.filter(item => !items.some(other => same(item, other)));
      older = page.next_cursor;
    }
    const area = $("scroll"), below = area.scrollHeight - area.scrollTop;
    items = [...found, ...items];
    render();
    area.scrollTop = area.scrollHeight - below;
  } catch (error) { failed(error); }
  finally { $("earlier").disabled = false; }
}

// Drawing.

let waiting = null;
function soon() { waiting = waiting || setTimeout(() => { waiting = null; render(); }, 80); }

const first = text => text ? text[0].toUpperCase() + text.slice(1) : "";
const EFFORTS = { xhigh: "Extra High" };
const effort = name => EFFORTS[name] || first(name);
const now = () => Date.now() / 1000 + skew;

function lasted(seconds) {
  seconds = Math.max(0, Math.floor(seconds));
  const hours = Math.floor(seconds / 3600), minutes = Math.floor(seconds / 60) % 60;
  return [hours && hours + "h", (hours || minutes) && minutes + "m", seconds % 60 + "s"].filter(Boolean).join(" ");
}

function render() {
  if ($("app").hidden) return;
  const thread = threads.get(open), run = thread && thread.run, start = atHome();
  $("home").hidden = !start; $("thread").hidden = start;
  $("greeting").textContent = settings.greeting || "";
  $("title").textContent = thread ? thread.title : "";
  $("state").textContent = thread ? thread.state : "";
  document.title = thread ? thread.title + " · O.R.S.I." : "O.R.S.I.";
  const corner = start ? "Settings" : "New thread";
  if ($("corner").getAttribute("aria-label") !== corner) {
    $("corner").setAttribute("aria-label", corner);
    $("corner").replaceChildren(icon(start ? "settings" : "new"));
  }
  const asking = [...threads.values()].some(other => other.approval && other !== thread);
  $("menu").classList.toggle("attention", asking);
  $("menu").setAttribute("aria-label", asking ? "Threads, one needs your approval" : "Threads");
  $("stop").hidden = !run;
  $("stop").disabled = !!(run && run.stopping);
  const guiding = run && run.takes_guidance;
  $("text").placeholder = guiding ? "Add to this task" : start ? "Ask O.R.S.I." : "Message";
  $("text").setAttribute("aria-label", guiding ? "Add to what O.R.S.I. is doing" : "Message");
  place($("tray"), files.map(file => file.card));
  $("tray").hidden = !files.length;
  ready();
  voice();
  picker();
  rows();
  review(thread && thread.approval);
  if ($("settings").open) choices();
  if (start) return;
  const saved = items.flatMap(entries), message = going();
  if (message && !accepted(message)) saved.push(message.row = message.row || mineRow({ content: message.text, sending: message.files }));
  place($("messages"), saved);
  $("earlier").hidden = !older;
  const guidance = (thread ? thread.guidance : []).filter(item => !returned.has(item.guidance_id) && (run || item.state === "undelivered"));
  for (const [id, item] of adding) if (run && item.thread_id === open && !guidance.some(other => other.guidance_id === id))
    guidance.push({ guidance_id: id, text: item.text, state: "sending" });
  place($("added"), guidance.map(item => drawnOnce("added " + item.guidance_id, item.state, () => added(item))));
  work(thread, message);
  settle();
}

function ready() {
  const run = (threads.get(open) || {}).run, text = !!$("text").value.trim(), loaded = files.every(file => file.file_id);
  $("send").disabled = !!busy || (run ? !run.takes_guidance || !text || files.length > 0 : !loaded || !text && !files.length);
  $("send").title = run && files.length ? "Files can be sent when this task is done" : "";
  const speak = !run && !text && !files.length && !busy && !talking && !!(settings.live_models || []).length;
  $("talk").hidden = !speak;
  $("send").hidden = speak || !!run && !text;
  $("dictate").hidden = !!talking || !!run && text;
  $("dictation").hidden = !take;
  for (const id of ["add", "text", "pick"]) $(id).hidden = !!take;
  if (take) for (const id of ["dictate", "talk", "send"]) $(id).hidden = true;
}

function rows() { if ($("drawer").classList.contains("open") && !(drag && drag.sideways)) fill(); }

function fill() {
  const wanted = $("find").value.trim().toLocaleLowerCase();
  const found = [...threads.values()].filter(thread => thread.title.toLocaleLowerCase().includes(wanted))
    .sort((a, b) => a.activity_at < b.activity_at ? 1 : -1);
  $("threads").replaceChildren(...found.map(thread => {
    const item = make("li", thread.state.split(" ")[0]), button = make("button");
    button.append(make("span", "", thread.title), make("small", "", thread.state));
    if (thread.thread_id === open) button.setAttribute("aria-current", "true");
    button.addEventListener("click", () => { drawer(false); show(thread.thread_id).catch(failed); });
    item.append(button);
    return item;
  }));
  $("none").textContent = wanted ? "No threads found" : "No threads yet";
  $("none").hidden = !!found.length;
}

function drawnOnce(key, signature, build) {
  const before = drawn.get(key);
  if (before && before.signature === signature) return before.element;
  const element = build();
  drawn.set(key, { signature, element });
  return element;
}

function when(at) {
  const time = new Date(at);
  if (!at || isNaN(time)) return "";
  const today = time.toDateString() === new Date().toDateString();
  return time.toLocaleString([], today ? { timeStyle: "short" } : { dateStyle: "medium", timeStyle: "short" });
}

// One saved message and the text that was added to it while it was worked on.
function entries(item, at) {
  const key = [item.turn_id, item.role, item.at].join(" "), question = items[at - 1];
  const asked = item.role === "assistant" && question && question.role === "user" && question.turn_id === item.turn_id ? question.at : null;
  const watched = item.role === "assistant" && told.get(open + " " + item.turn_id) || { steps: [], seconds: null };
  const row = drawnOnce(key, JSON.stringify([item, asked, watched]),
    () => item.role === "user" ? mineRow(item) : reply(item, asked, watched));
  return [row, ...item.guidance.map((text, index) =>
    drawnOnce(key + " " + index, text.text, () => added({ ...text, state: "delivered" })))];
}

function mineRow(item) {
  const row = make("li", "user"), meta = make("div", "meta");
  if (item.skill) meta.append(make("span", "skill", item.skill));
  meta.append(make("span", "", when(item.at)));
  row.append(meta);
  if (item.images && item.images.length) row.append(strip(item.images));
  const shots = (item.sending || []).filter(file => file.preview);
  if (shots.length) {
    const box = make("div", "pictures");
    for (const file of shots) {
      const frame = make("div", "picture"), view = make("img");
      view.alt = file.name; view.src = file.preview;
      frame.append(view); box.append(frame);
    }
    row.append(box);
  }
  for (const file of item.sending || []) if (!file.preview) row.append(make("p", "file", file.name));
  for (const name of item.files || []) row.append(make("p", "file", name));
  if (item.content) row.append(make("div", "bubble", item.content));
  return row;
}

function reply(item, asked, { steps, seconds }) {
  const row = make("li", "message");
  if (seconds === null) seconds = asked && item.at ? (new Date(item.at) - new Date(asked)) / 1000 : -1;
  const time = seconds >= 0 ? `${item.stopped ? "Stopped" : "Worked"} for ${lasted(seconds)}` : "";
  if (steps.length) {
    const past = make("details", "timing");
    past.append(make("summary", "", time || "Steps"), ...steps.map(step));
    row.append(past);
  } else if (time) row.append(make("p", "timing", time));
  const mine = live && live.turn_id === item.turn_id, over = !(threads.get(open) || {}).run;
  if (mine && over && !item.images.length) { row.append(live.frame.element); live = null; }  // It says why there is no picture.
  if (item.notice) row.append(make("p", "caution", item.notice));
  if (item.images.length) {
    const frame = mine && live.frame.active ? live.frame : null;
    if (frame) {
      live = null;  // The picture arrives in the frame that was waiting for it.
      frame.show(picture(item.images, 0));
      row.append(frame.element);
    } else if (item.images.length === 1) row.append(strip(item.images));
    else { const one = make("div", "pictures"); one.append(picture(item.images, 0)); row.append(one); }
    if (item.images.length > 1) row.append(strip(item.images, "more"));
  }
  if (item.content) row.append(Markdown.draw(make("div", "reply"), item.content, copy, item.colors));
  if (item.interactive) row.append(make("p", "file", "This answer has an interactive part. Open it on the computer."));
  for (const name of item.files) row.append(make("p", "file", `${name} · on the computer`));
  if (item.content) {
    const actions = make("div", "actions");
    actions.append(copy(item.content, "Copy message"));
    row.append(actions);
  }
  return row;
}

function copy(text, label) {
  const button = make("button", "copy");
  button.type = "button";
  button.setAttribute("aria-label", label);
  button.append(icon("copy"));
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(text);
      button.replaceChildren(icon("check"));
      setTimeout(() => button.replaceChildren(icon("copy")), 1500);
    } catch (error) { notice("This browser did not allow copying.", true); }
  });
  return button;
}

function step(item) {
  if (!item.operation) return Markdown.draw(make("div", "step reply"), item.text, copy);
  const row = make("p", "step operation");
  row.append(make("span", "", "›_"), make("span", "", item.text));
  return row;
}

const STATES = { sending: "Sending…", waiting: "Waiting for the next step", delivered: "Added while working", undelivered: "Not delivered" };

function added(item) {
  const row = make("li", "user"), meta = make("div", "meta");
  meta.append(make("span", "", STATES[item.state]));
  row.append(meta, make("div", "bubble", item.text));
  if (item.state === "undelivered") {
    const id = open, again = make("button", "again", "Use again");
    again.addEventListener("click", () => { returned.add(item.guidance_id); restore(id, [item.text]); render(); });
    row.append(again);
  }
  return row;
}

function restore(id, texts, back = []) {
  if (back.length && id === open) files = [...back, ...files];
  else if (back.length) trays.set(id, [...back, ...trays.get(id) || []]);
  const before = (id === open ? $("text").value : drafts.get(id) || "").trim();
  const text = [...texts, before].filter(Boolean).join("\n\n");
  if (id === open) { $("text").value = text; grow(); ready(); } else drafts.set(id, text);
}

// Follow what became of the text added to a run, including what was accepted while the connection was lost.
function guided(thread) {
  for (const item of thread.guidance) adding.delete(item.guidance_id);
  if (pending && thread.guidance.some(item => item.guidance_id === pending.request_id)) {
    if (open === thread.thread_id && $("text").value.trim() === pending.text) { $("text").value = ""; grow(); }
    pending = null;
  }
  if (thread.run) return;  // Together after the run, so they keep their order.
  const back = thread.guidance.filter(item => item.state === "undelivered" && mine.delete(item.guidance_id));
  if (!back.length) return;
  for (const item of back) returned.add(item.guidance_id);
  restore(thread.thread_id, back.map(item => item.text));
  if (open === thread.thread_id) notice("O.R.S.I. did not read this in time. Send it as a new message.", true);
}

// The message that is on its way in the open thread, or was accepted but not saved yet.
const going = () => sending && sending.from === open && !sending.left ? sending : sent && sent.thread_id === open ? sent : null;
const accepted = message => items.some(item => item.role === "user" && item.turn_id &&
  (item.turn_id === message.turn_id || item.content === message.text && !message.before.has(item.turn_id)));

// What happens now: elapsed time, finished steps, and the text or picture that is being made.
function work(thread, message) {
  const run = thread && thread.run, parts = [];
  const dots = () => drawnOnce("dots", "", () => {
    const row = make("div", "dots");
    row.setAttribute("aria-hidden", "true");
    row.append(make("i"), make("i"), make("i"));
    return row;
  });
  if (run) {
    if (sent && sent.run_id === run.run_id) sent.turn_id = run.turn_id || sent.turn_id;
    if (live && live.run_id !== run.run_id) { live.frame.stop(""); live = null; }
    if (run.image_ratio && !live) live = { run_id: run.run_id, frame: new Artwork.Frame(run.image_ratio) };
    if (live) live.turn_id = run.turn_id || live.turn_id;
    parts.push(drawnOnce("elapsed", run.run_id, () => { const row = make("p", "timing"); row.id = "elapsed"; return row; }));
    parts.push(...thread.steps.map((item, at) => drawnOnce("step " + at, run.run_id + item.text, () => step(item))));
    if (thread.partial_text) parts.push(drawnOnce("partial", thread.partial_text,
      () => Markdown.draw(make("div", "reply"), thread.partial_text, copy)));
    if (live) {
      if (run.stopping) live.frame.stop("Stopping image generation…");
      parts.push(live.frame.element);
    } else {
      const activity = drawnOnce("activity", "", () => { const row = make("p"); row.id = "activity"; return row; });
      const text = run.activity || thread.state + "…";
      if (activity.textContent !== text) activity.textContent = text;
      if (!thread.partial_text) parts.push(activity);
      parts.push(dots());
    }
  } else if (message && !message.known) {
    parts.push(dots());
  } else if (thread) {
    if (live) parts.push(live.frame.element);
    const last = items[items.length - 1], seen = last ? last.content + (last.notice || "") : "";
    if (thread.failure && !seen.includes(thread.failure))
      parts.push(drawnOnce("failure", thread.failure, () => make("p", "failure", thread.failure)));
  }
  place($("work"), parts);
  $("work").hidden = !parts.length;
  tick();
}

// A run of this thread is over. Its picture moves into the answer. Without one, the frame says why.
function ended(id) {
  const thread = threads.get(id);
  if (!thread || thread.run) return;
  const status = thread.state === "Failed" ? "Image generation failed" : "Image generation stopped";
  const made = live && items.some(item => item.role === "assistant" && item.turn_id === live.turn_id && item.images.length);
  const image = live && !made;
  if (image) live.frame.stop(status);
  else if (live && !live.frame.active) live = null;
  if (sent && sent.thread_id === id && sent.known) {
    // Like in the window, the text of a picture that wasn't made returns to the message box.
    if (image || !accepted(sent)) {
      restore(id, [sent.text]);
      if (sent.files.length) notice("This message was not kept. Attach its files again to send it.", true);
    }
    forget(sent.files);
    sent = null;
  }
}

function tick() {
  const thread = threads.get(open);
  if (thread && thread.run && $("elapsed")) $("elapsed").textContent = `Working for ${lasted(now() - thread.run.started_at)}`;
  if (thread && thread.approval) {
    const left = Math.max(0, Math.round(thread.approval.expires_at - now()));
    $("deadline").textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")} to approve`;
  }
}
setInterval(tick, 1000);

function review(approval) {
  const id = approval ? approval.approval_id : "";
  $("review").hidden = !approval;
  if ($("review").dataset.approval === id) return;
  $("review").dataset.approval = id;
  $("operation").textContent = approval ? approval.title || approval.capability : "";
  const resource = approval && approval.resource || "", preview = approval && approval.preview || "";
  $("resource").textContent = preview.includes(resource) ? "" : resource;
  $("resource").hidden = !$("resource").textContent;
  $("kind").textContent = approval && approval.heading || "";
  $("kind").hidden = !$("kind").textContent;
  $("preview").textContent = preview;
  $("preview").hidden = !preview;
  $("preview").scrollTop = 0;
  // A review can appear under a finger that was about to do something else.
  for (const button of [$("approve"), $("deny")]) button.disabled = true;
  if (approval) setTimeout(() => { if ($("review").dataset.approval === id) $("approve").disabled = $("deny").disabled = false; }, 700);
}

// Pictures.

async function small(id, image) {
  if (pictures.has(image.id)) return pictures.get(image.id);
  const response = await request(about(id, "pictures/" + encodeURIComponent(image.id)));
  const address = URL.createObjectURL(await response.blob());
  if (generation === null) { URL.revokeObjectURL(address); throw new Error("Signed out"); }
  if (pictures.has(image.id)) { URL.revokeObjectURL(address); return pictures.get(image.id); }  // Drawn twice at once.
  pictures.set(image.id, address);
  if (pictures.size > 80) {
    const [oldest] = pictures.keys();
    URL.revokeObjectURL(pictures.get(oldest)); pictures.delete(oldest);
  }
  return address;
}

function picture(images, index) {
  const id = open, image = images[index], button = make("button", "picture"), view = make("img");
  button.type = "button";
  button.setAttribute("aria-label", "Open image " + image.name);
  view.alt = image.name;
  button.append(view);
  button.addEventListener("click", () => look(id, images, index));
  small(id, image).then(async address => { view.src = address; await view.decode(); button.dispatchEvent(new Event("orsi-ready")); })
    .catch(() => {
      button.disabled = true; button.classList.add("missing"); button.replaceChildren("Preview unavailable");
      button.dispatchEvent(new Event("orsi-failed"));
    });
  return button;
}

function strip(images, kind) {
  const row = make("div", "pictures " + (kind || ""));
  row.append(...images.map((_, index) => picture(images, index)));
  return row;
}

let looking = null, full = null;
async function look(id, images, index) {
  const image = images[index], mark = looking = { id, images, index };
  if (!$("viewer").open) $("viewer").showModal();
  const single = images.length < 2;
  $("counter").textContent = single ? "" : `${index + 1} / ${images.length}`;
  for (const part of ["previous", "following", "counter"]) $(part).hidden = single;
  $("previous").disabled = index === 0; $("following").disabled = index === images.length - 1;
  $("save").hidden = true;
  const view = make("img");
  view.alt = image.name;
  if (pictures.has(image.id)) { view.src = pictures.get(image.id); $("stage").replaceChildren(view); }
  else $("stage").textContent = "Loading image…";
  try {
    const response = await request(about(id, `pictures/${encodeURIComponent(image.id)}?full=1`));
    const address = URL.createObjectURL(await response.blob());
    if (looking !== mark) return URL.revokeObjectURL(address);
    if (full) URL.revokeObjectURL(full);
    full = address;
    view.src = address;
    $("stage").replaceChildren(view);
    $("save").href = address; $("save").download = image.name; $("save").hidden = false;
  } catch (error) {
    if (looking !== mark) return;
    if (!pictures.has(image.id)) $("stage").textContent = "This image is unavailable.";
    failed(error);
  }
}

function turn(by) {
  const next = looking && looking.index + by;
  if (looking && next >= 0 && next < looking.images.length) look(looking.id, looking.images, next);
}
$("previous").addEventListener("click", () => turn(-1));
$("following").addEventListener("click", () => turn(1));
$("close-viewer").addEventListener("click", () => $("viewer").close());
$("viewer").addEventListener("close", () => {
  looking = null;
  $("stage").replaceChildren(); $("save").removeAttribute("href");
  if (full) URL.revokeObjectURL(full);
  full = null;
});
$("viewer").addEventListener("keydown", event => {
  if (event.key === "ArrowLeft") turn(-1);
  if (event.key === "ArrowRight") turn(1);
});
let touched = null;
$("stage").addEventListener("touchstart", event => { touched = event.touches.length === 1 ? event.touches[0].clientX : null; }, { passive: true });
$("stage").addEventListener("touchend", event => {
  const moved = touched === null ? 0 : event.changedTouches[0].clientX - touched;
  touched = null;
  if (Math.abs(moved) > 60 && (!window.visualViewport || visualViewport.scale < 1.05)) turn(moved > 0 ? -1 : 1);
}, { passive: true });

// Staying at the newest text unless the user scrolled up.

const far = () => $("scroll").scrollHeight - $("scroll").scrollTop - $("scroll").clientHeight;
function settle() {
  if (stuck && !atHome()) $("scroll").scrollTop = $("scroll").scrollHeight;
  $("latest").hidden = atHome() || far() < 120;
}
$("scroll").addEventListener("scroll", () => { stuck = atHome() || far() < 60; $("latest").hidden = atHome() || far() < 120; }, { passive: true });
$("latest").addEventListener("click", () => { stuck = true; settle(); });
const sizes = new ResizeObserver(settle);
sizes.observe($("thread")); sizes.observe($("scroll"));

// The keyboard of a phone covers a page instead of shrinking it. While one is open, the app takes the space above it.
function fit() {
  const area = window.visualViewport, root = document.documentElement;
  if (!area || area.scale > 1.01) return;
  const field = document.activeElement && document.activeElement.matches("textarea, input:not([type=range], [type=file])");
  // Without a field the keyboard is closed or closing. The style sheet knows the size then, some phones still report the old one.
  const typing = field && Math.max(innerHeight, root.clientHeight) - area.height > 120;  // Not only a bar of the browser.
  root.classList.toggle("typing", typing);
  if (!field) { root.style.removeProperty("--height"); root.style.removeProperty("--shift"); return; }
  // An iPhone moves the whole page up to show the field. The app has made room itself, so that is taken back.
  if (typing && area.offsetTop > 0) scrollTo(0, 0);
  root.style.setProperty("--height", area.height + "px");
  root.style.setProperty("--shift", area.offsetTop + "px");
}
if (window.visualViewport) for (const kind of ["resize", "scroll"]) visualViewport.addEventListener(kind, fit);
for (const kind of ["focusin", "focusout"]) document.addEventListener(kind, () => requestAnimationFrame(fit));
fit();

// Pulling the text down puts the keyboard away, like in other chats.
let pulled = null;
$("scroll").addEventListener("touchstart", event => {
  pulled = event.touches.length === 1 && document.documentElement.classList.contains("typing") ? event.touches[0].clientY : null;
}, { passive: true });
$("scroll").addEventListener("touchmove", event => {
  if (pulled === null || event.touches[0].clientY - pulled < 70) return;
  pulled = null;
  $("text").blur();
}, { passive: true });

function grow() {
  $("text").style.height = "auto";
  $("text").style.height = $("text").scrollHeight + "px";
}

// The drawer and the choices that apply.

function drawer(visible, seconds = .26) {
  const side = $("drawer"), shade = $("scrim"), listed = side.classList.contains("dragged");
  drag = null;
  for (const part of [side, shade]) {
    part.style.setProperty("--slide", seconds + "s");
    part.classList.remove("dragged"); part.classList.toggle("open", visible);
    part.style.transform = part.style.opacity = "";  // From where the finger left it.
  }
  side.inert = !visible; $("app").inert = visible;
  $("menu").setAttribute("aria-expanded", String(visible));
  if (visible) { if (!listed) list(); $("close-drawer").focus({ preventScroll: true }); }
  else if (document.activeElement === $("find")) $("find").blur();
  if (talking) voice();
}
function list() { $("find").value = ""; fill(); $("threads").scrollTop = 0; }

function choices() {
  const thread = threads.get(open), values = { ...(thread || settings.new_thread), ...chosen() };
  const onOff = value => value === null || value === undefined ? "Unavailable" : value ? "On" : "Off";
  const groups = [
    ["O.R.S.I.", [["Actions", settings.review_required ? "Ask before each one" : "Automatic"], ["Memory", onOff(settings.memory)],
                  ["Image generation", onOff(settings.image_generation)]]],
    [thread ? "This thread" : "New threads", [["Model", values.model], ["Effort", effort(values.reasoning)],
      ["Runs on", { cloud: "Cloud", subscription: "ChatGPT plan", claude: "Claude plan", local: "This computer" }[values.mode]], ["Folder", values.directory || "None"]]]];
  $("choices").replaceChildren(...groups.flatMap(([title, list]) => {
    const table = make("dl");
    for (const [name, value] of list) {
      if (!value) continue;  // A thread that is not loaded has no model yet.
      const row = make("div");
      row.append(make("dt", "", name), make("dd", "", value));
      table.append(row);
    }
    return [make("h3", "", title), table];
  }));
}

function openSettings() { drawer(false); choices(); $("settings").showModal(); }
$("menu").addEventListener("click", () => drawer(true));
$("close-drawer").addEventListener("click", () => { drawer(false); $("menu").focus({ preventScroll: true }); });
$("drawer").addEventListener("keydown", event => { if (event.key === "Escape") drawer(false); });
$("scrim").addEventListener("click", () => drawer(false));

// The drawer follows a finger: to the right from anywhere in the app, to the left on the drawer. When the finger lets go,
// it goes on at that speed in the direction of the swipe, or to the nearer side if it was slow.
let drag = null;
const DEAD = 10;
document.addEventListener("touchstart", event => {
  const on = event.target, visible = $("drawer").classList.contains("open");
  if (drag && drag.sideways) drawer(drag.visible);  // A second finger.
  drag = null;
  if (event.touches.length !== 1 || !on.closest(visible ? "#drawer, #scrim" : "#app") || on.closest("input, textarea, select, #effort")
      || window.visualViewport && visualViewport.scale > 1.05) return;
  const { clientX: x, clientY: y } = event.touches[0];
  const own = drag = { x, y, visible, at: visible ? 1 : 0, points: [[event.timeStamp, x]] };
  // On the touched element itself: when a new list or text replaces it, only the element still hears about the finger.
  const move = event => { if (drag === own) pull(event); };
  const end = event => {
    on.removeEventListener("touchmove", move); on.removeEventListener("touchend", end); on.removeEventListener("touchcancel", end);
    if (drag === own) letGo(event);
  };
  on.addEventListener("touchmove", move, { passive: true });
  on.addEventListener("touchend", end); on.addEventListener("touchcancel", end);
}, { passive: true });

function pull(event) {
  const { clientX: x, clientY: y } = event.touches[0], by = x - drag.x, down = Math.abs(y - drag.y), side = $("drawer");
  if (!drag.sideways) {
    if (Math.max(Math.abs(by), down) < DEAD) return;
    if (down >= Math.abs(by) || by > 0 === drag.visible || !getSelection().isCollapsed || scrolls(event.target, by)) { drag = null; return; }
    drag.sideways = true;
    drag.width = side.offsetWidth;
    // It may still be moving from the last time.
    const now = 1 + new DOMMatrix(getComputedStyle(side).transform).m41 / drag.width;
    drag.from = Math.min(1, Math.max(0, now)) - Math.sign(by) * DEAD / drag.width;
    if (!drag.visible) list();
    for (const part of [side, $("scrim")]) part.classList.add("dragged");
  }
  drag.points.push([event.timeStamp, x]);
  while (event.timeStamp - drag.points[0][0] > 100) drag.points.shift();
  drag.at = Math.min(1, Math.max(0, drag.from + by / drag.width));
  side.style.transform = `translate3d(${(drag.at - 1) * drag.width}px, 0, 0)`;
  $("scrim").style.opacity = drag.at;
}

function letGo(event) {
  const { sideways, visible, at, width, points } = drag;
  drag = null;
  if (!sideways) return;
  if (event.type === "touchcancel") { drawer(visible); return; }
  if (event.cancelable) event.preventDefault();  // Not a tap on what is under the finger.
  const [[since, first], [, last]] = [points[0], points[points.length - 1]];
  const speed = (last - first) / Math.max(16, event.timeStamp - since);  // Pixels in a millisecond. A rest before letting go makes it slow.
  const opens = Math.abs(speed) > .3 ? speed > 0 : at > .5;
  const left = (opens ? 1 - at : at) * width, onward = speed > 0 === opens ? Math.abs(speed) : 0;
  drawer(opens, Math.min(.3, Math.max(.12, 3.5 * left / Math.max(onward, .01) / 1000)));  // The curve starts at 3.5 times its average speed.
}

/* Whether something under the finger, such as wide code or a table, can still scroll that way. */
function scrolls(element, by) {
  for (let part = element; part && part.id !== "app" && part.id !== "drawer"; part = part.parentElement) {
    const room = part.scrollWidth - part.clientWidth;
    if (room > 1 && /auto|scroll/.test(getComputedStyle(part).overflowX) && (by > 0 ? part.scrollLeft > 0 : part.scrollLeft < room - 1)) return true;
  }
  return false;
}
$("find").addEventListener("input", rows);
$("go-home").addEventListener("click", () => { drawer(false); home(); });
$("new").addEventListener("click", () => { drawer(false); home(); $("text").focus(); });
$("go-settings").addEventListener("click", openSettings);
$("close-settings").addEventListener("click", () => $("settings").close());
$("settings").addEventListener("click", event => { if (event.target === $("settings")) $("settings").close(); });
$("corner").addEventListener("click", () => { if (atHome()) openSettings(); else { home(); $("text").focus(); } });
$("sign-out").addEventListener("click", async () => {
  try {
    await Promise.allSettled([...files, ...[...trays.values()].flat()].map(remove));
    await call("/api/sign-out", {});
    signedOut();
  } catch (error) { failed(error); }
});
$("earlier").addEventListener("click", earlier);
addEventListener("popstate", () => {
  if ($("app").hidden) return;
  drawer(false);
  const id = history.state && history.state.open;
  if (threads.has(id)) show(id).catch(failed); else home();
});

$("sign-in").addEventListener("submit", async event => {
  event.preventDefault();
  try {
    await call("/api/sign-in", { password: $("password").value });
    notice("");
    await load();
  } catch (error) {
    notice(error.wait ? `Too many attempts. Try again in ${error.wait} seconds.` : error.code ? error.message : "No connection to O.R.S.I.");
  } finally { $("password").value = ""; }
});

// The model and effort for the next message. The computer keeps them, and starts new threads with them.

let wanted = null, choosing = null, sliding = null, picking = null;

// What applies to the open thread. One that isn't loaded on the computer starts with the saved choice.
function chosen() {
  const thread = threads.get(open), { mode, model, model_id, reasoning } = thread && thread.model ? thread : settings.new_thread || {};
  const found = wanted && wanted.place === open && offered(mode).find(item => item.id === wanted.model_id);
  return found ? { mode, model: found.name, model_id: found.id, reasoning: wanted.reasoning } : { mode, model, model_id, reasoning };
}
const offered = mode => (mode === "subscription" || mode === "claude" ? settings[mode + "_models"] : settings.models) || [];
const levels = value => (offered(value.mode).find(item => item.id === value.model_id) || {}).efforts || [];

function choose(model_id, reasoning) {
  const now = chosen();
  if (now.model_id === model_id && now.reasoning === reasoning) return;
  wanted = { place: open, model_id, reasoning };
  render();
  if (choosing) return;  // The newest choice goes out when the one before has arrived.
  choosing = tellChoice().finally(() => { choosing = null; render(); });
  choosing.catch(failed);
}

async function tellChoice() {
  while (wanted) {
    const next = wanted, { place, model_id, reasoning } = next, thread_id = threads.has(place) ? place : undefined;
    try {
      await call("/api/model", { generation, model: model_id, reasoning, thread_id });
      const thread = threads.get(place), mode = (thread && thread.model ? thread : settings.new_thread || {}).mode;
      const found = offered(mode).find(item => item.id === model_id);
      if (found) {
        found.reasoning = reasoning;
        for (const row of [settings.new_thread, thread && thread.model ? thread : null]) if (row && row.mode === mode)
          Object.assign(row, { model: found.name, model_id, reasoning });
      }
    } catch (error) { wanted = null; throw error; }
    if (wanted === next) wanted = null;
  }
}

function openPicker(visible, list = false) {
  picking = visible ? { place: open, list } : null;
  sliding = null;
  picker();
  if (picking && list) {
    const current = $("models").querySelector("[aria-current]");
    if (current) current.scrollIntoView({ block: "center" });
  }
}

function picker() {
  const now = chosen(), run = (threads.get(open) || {}).run, efforts = levels(now), able = now.mode !== "local" && !!efforts.length && !run;
  if (picking && (!able || picking.place !== open || $("composer").hidden || $("pick").hidden)) picking = sliding = null;
  const name = (now.model || "").replace(/^GPT-/, ""), at = sliding === null ? efforts.indexOf(now.reasoning) : sliding;
  for (const id of ["pick", "pick-model"]) {
    const [model, level] = $(id).children, text = effort(id === "pick" ? now.reasoning : efforts[at]);
    if (model.textContent !== name) model.textContent = name;
    if (level.textContent !== text) level.textContent = text;
  }
  $("pick").disabled = !able;
  $("pick").title = run ? "The model can be changed when this task is done" : now.mode === "local" ? "Choose a Cloud model on the computer first" : "";
  $("pick").setAttribute("aria-label", ["Model and effort:", name, effort(now.reasoning)].join(" "));
  $("pick").setAttribute("aria-expanded", String(!!picking));
  $("picker").hidden = !picking;
  if (!picking) return;
  $("pick-model").setAttribute("aria-expanded", String(picking.list));
  $("models").hidden = !picking.list; $("effort").hidden = picking.list || efforts.length < 2;
  const part = index => index / Math.max(1, efforts.length - 1);
  if ($("dots").children.length !== efforts.length) $("dots").replaceChildren(...efforts.map((_, index) => {
    const dot = make("i");
    dot.style.setProperty("--at", part(index));
    return dot;
  }));
  $("thumb").style.setProperty("--at", part(Math.max(0, at)));
  $("level").max = efforts.length - 1;
  if (Number($("level").value) !== at) $("level").value = at;
  $("level").setAttribute("aria-valuetext", effort(efforts[at]));
  const list = offered(now.mode), drawing = JSON.stringify([list.map(item => [item.id, item.name]), now.model_id]);
  if ($("models").dataset.drawn === drawing) return;
  $("models").dataset.drawn = drawing;
  $("models").replaceChildren(...list.map(item => {
    const row = make("li"), button = make("button", "", item.name);
    button.type = "button";
    if (item.id === now.model_id) { button.setAttribute("aria-current", "true"); button.append(icon("check")); }
    button.addEventListener("click", () => {
      choose(item.id, (offered(now.mode).find(other => other.id === item.id) || item).reasoning);
      openPicker(true);
    });
    row.append(button);
    return row;
  }));
}

$("pick").addEventListener("click", () => openPicker(!picking));
$("pick-model").addEventListener("click", () => openPicker(true, !picking.list));
document.addEventListener("pointerdown", event => {
  if (picking && !$("picker").contains(event.target) && !$("pick").contains(event.target)) openPicker(false);
});
document.addEventListener("keydown", event => {
  if (event.key !== "Escape" || !picking) return;
  openPicker(false); $("pick").focus({ preventScroll: true });
});

// Tapping or dragging anywhere on the bar moves the knob. It counts when it is let go.
function slideTo(event) {
  const box = $("effort").getBoundingClientRect(), last = levels(chosen()).length - 1, edge = 10 + $("thumb").offsetWidth / 2;
  sliding = Math.round(Math.max(0, Math.min(1, (event.clientX - box.left - edge) / (box.width - 2 * edge))) * last);
  picker();
}
$("effort").addEventListener("pointerdown", event => {
  if (event.button || !event.isPrimary) return;
  event.preventDefault();
  $("effort").setPointerCapture(event.pointerId);
  slideTo(event);
});
$("effort").addEventListener("pointermove", event => { if (sliding !== null && $("effort").hasPointerCapture(event.pointerId)) slideTo(event); });
$("effort").addEventListener("pointerup", slid);
$("effort").addEventListener("pointercancel", () => { sliding = null; picker(); });
let settled = null;
$("level").addEventListener("input", () => {
  sliding = Number($("level").value);
  picker();
  clearTimeout(settled); settled = setTimeout(slid, 350);
});
function slid() {
  if (sliding === null) return;
  const now = chosen(), level = levels(now)[sliding];
  sliding = null;
  if (level) choose(now.model_id, level);
  picker();
}

// Sending, stopping and answering a review.

let busy = false;
$("text").addEventListener("input", () => { grow(); ready(); });
$("text").addEventListener("keydown", event => {
  // On a phone, Enter starts a new line. With a mouse and a real keyboard it sends, like in the window.
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || !matchMedia("(hover: hover) and (pointer: fine)").matches) return;
  event.preventDefault();
  if (!$("send").disabled) $("composer").requestSubmit();
});
// The same content for the same place keeps its ID until it is accepted, so a retry never sends twice.
function ticket(...about) {
  const key = JSON.stringify(about);
  if (!pending || pending.key !== key) pending = { key, text: $("text").value.trim(), request_id: crypto.randomUUID() };
  return pending;
}

function emptyBox() { $("text").value = ""; grow(); stuck = true; notice(""); }

$("composer").addEventListener("submit", event => {
  event.preventDefault();
  if ($("send").disabled || busy) return;
  const run = (threads.get(open) || {}).run, text = $("text").value.trim();
  if (run) guide(open, run.run_id, text); else post(open, text);
});

// The message shows right away and returns to its box if the computer doesn't take it.
async function post(from, text) {
  const thread_id = from === HOME ? undefined : from, ids = files.map(file => file.file_id);
  const asked = ticket(thread_id, text, ids);
  const message = sending = { from, text, files, before: new Set(items.map(item => item.turn_id)) };
  files = []; busy = true;
  emptyBox(); render();
  try {
    if (choosing) await choosing;
    if (sending !== message) return;
    const started = await call("/api/messages", { text, thread_id, request_id: asked.request_id, generation, files: ids.length ? ids : undefined });
    if (sending !== message) return;  // Signed out.
    sending = null; busy = false;
    if (pending === asked) pending = null;
    if (sent) forget(sent.files);
    sent = Object.assign(message, { run_id: started.run_id, thread_id: started.thread_id, known: seen.get(started.thread_id) === started.run_id });
    if (open !== from || message.left) return;
    if (from === HOME) carry(started.thread_id);
    await show(started.thread_id);
  } catch (error) {
    if (sending === message) { sending = null; restore(from, [text], message.files); }
    failed(error);
  } finally { busy = false; render(); }
}

// What was typed, attached or said since then belongs to the new thread as well.
function carry(id) {
  if ($("text").value) { drafts.set(id, $("text").value); $("text").value = ""; }
  if (files.length) { trays.set(id, files); files = []; }
  if (take) take.thread = id;
}

async function guide(id, run_id, text) {
  const asked = ticket(id, run_id, text);
  mine.add(asked.request_id);
  adding.set(asked.request_id, { thread_id: id, text });
  busy = true;
  emptyBox(); render();
  try {
    await call(about(id, "guidance"), { run_id, text, request_id: asked.request_id });
    if (pending === asked) pending = null;
  } catch (error) {
    if (adding.delete(asked.request_id)) restore(id, [text]);
    failed(error);
  } finally { busy = false; render(); }
}

$("stop").addEventListener("click", () => {
  const thread = threads.get(open);
  if (!thread || !thread.run) return;
  $("stop").disabled = true;
  call(about(open, "cancel"), { run_id: thread.run.run_id }).catch(error => { failed(error); render(); });
});
for (const [id, approved] of [["approve", true], ["deny", false]]) $(id).addEventListener("click", () => {
  const thread = threads.get(open);
  if (!thread || !thread.approval || thread.approval.approval_id !== $("review").dataset.approval) return;
  $("approve").disabled = $("deny").disabled = true;
  call(about(open, "decision"), { run_id: thread.run.run_id, approval_id: thread.approval.approval_id, approved })
    .catch(error => { failed(error); $("approve").disabled = $("deny").disabled = false; });
});

// Files and photos. They are sent ahead, so the message itself goes out at once.

const MAX_FILE = 50e6, MAX_PIXELS = 40e6, LANES = [Promise.resolve(), Promise.resolve()];
let lane = 0;

function attach(list) {
  for (const source of list) {
    if (files.length >= 20) { notice("Up to 20 files fit in one message.", true); break; }
    const file = { name: source.name || "Photo", source }, remover = make("button", "remove");
    file.card = make("li", "attachment");
    file.face = make("span", "face"); file.face.append(icon("file"));
    file.bar = make("progress"); file.bar.max = 1;
    file.bar.setAttribute("aria-label", "Uploading " + file.name);
    remover.type = "button"; remover.setAttribute("aria-label", "Remove " + file.name);
    remover.append(icon("close"));
    remover.addEventListener("click", () => { remove(file); render(); });
    file.card.append(file.face, make("span", "name", file.name), file.bar, remover);
    files.push(file);
    // Two at a time leaves connections for everything else.
    const at = lane++ % LANES.length, place = open;
    LANES[at] = LANES[at].then(() => upload(file, place));
  }
  render();
}

async function upload(file, place) {
  try {
    if (file.gone) return;
    const content = await prepared(file);
    if (file.gone) return;
    if (content.size > MAX_FILE) throw problem({ error: "invalid", message: "Files can be up to 50 MB." });
    if (!content.size) throw problem({ error: "invalid", message: "This file is empty." });
    const result = await transfer(file, content, place);
    file.file_id = result.file_id; file.name = result.name;
    if (file.gone) return remove(file);
    file.bar.remove();
    file.card.title = [result.name, result.detail].filter(Boolean).join("\n");
  } catch (error) {
    if (file.gone) return;
    discard(file);
    if (error.code && error.code !== "refused") notice(`${file.name}: ${error.message}`, true); else failed(error);
  } finally { file.source = null; render(); }
}

function transfer(file, content, place) {
  return new Promise((done, fail) => {
    const way = file.way = new XMLHttpRequest();
    way.open("POST", "/api/files" + (threads.has(place) ? "?thread_id=" + encodeURIComponent(place) : ""));
    way.setRequestHeader("Content-Type", "application/octet-stream");
    way.setRequestHeader("X-File-Name", encodeURIComponent(file.name));
    way.responseType = "json";
    way.upload.addEventListener("progress", event => { if (event.lengthComputable) file.bar.value = event.loaded / event.total; });
    way.upload.addEventListener("load", () => file.bar.removeAttribute("value"));  // Now the computer reads it.
    way.addEventListener("load", () => way.status === 200 && way.response ? done(way.response) : fail(problem(way.response)));
    for (const kind of ["error", "abort"]) way.addEventListener(kind, () => fail(problem()));
    way.send(content);
  });
}

// Make a preview, and turn a photo that the computer can't read into one it can.
async function prepared(file) {
  const heic = /hei[cf]/i.test(file.source.type) || /\.hei[cf]$/i.test(file.name);
  if (!heic && !/\.(png|jpe?g|webp|gif)$/i.test(file.name)) return file.source;
  let photo;
  try { photo = await createImageBitmap(file.source, { imageOrientation: "from-image" }); }
  catch (error) {
    if (heic) throw problem({ error: "invalid", message: "This browser can't open HEIC photos. Choose a JPEG." });
    return file.source;  // The computer says what is wrong with it.
  }
  try {
    const pixels = photo.width * photo.height, small = await scaled(photo, Math.min(1, 320 / Math.min(photo.width, photo.height)), "image/png");
    if (small && !file.gone) {
      file.preview = URL.createObjectURL(small);
      const view = make("img");
      view.alt = ""; view.src = file.preview;
      file.face.replaceChildren(view);
      file.card.classList.add("photo");
    }
    if (!heic && pixels <= MAX_PIXELS) return file.source;
    const copy = await scaled(photo, Math.min(1, Math.sqrt(16e6 / pixels)), "image/jpeg");
    if (!copy) throw problem({ error: "invalid", message: "This photo is too large for this browser." });
    file.name = file.name.replace(/\.[^.]*$/, "") + ".jpg";
    return copy;
  } finally { photo.close(); }
}

async function scaled(photo, by, kind) {
  const canvas = make("canvas");
  canvas.width = Math.max(1, Math.round(photo.width * by)); canvas.height = Math.max(1, Math.round(photo.height * by));
  canvas.getContext("2d").drawImage(photo, 0, 0, canvas.width, canvas.height);
  const made = await new Promise(done => canvas.toBlob(done, kind, .92));
  canvas.width = canvas.height = 0;  // Phones keep little memory for drawings.
  return made;
}

function forget(list) {
  for (const file of list) { if (file.preview) URL.revokeObjectURL(file.preview); file.preview = null; }
}

// Take a file out of its message, here only.
function discard(file) {
  file.gone = true;
  if (file.way) file.way.abort();
  forget([file]);
  files = files.filter(other => other !== file);
  for (const [id, list] of trays) trays.set(id, list.filter(other => other !== file));
}

function remove(file) {
  discard(file);
  const id = file.file_id;
  return id ? call(`/api/files/${encodeURIComponent(id)}/drop`, {}).catch(() => {}) : null;  // It expires anyway.
}

$("add").addEventListener("click", () => $("files").click());
$("files").addEventListener("change", () => { attach([...$("files").files]); $("files").value = ""; });
$("text").addEventListener("paste", event => {
  const list = [...event.clipboardData.files];
  if (!list.length || event.clipboardData.getData("text/plain")) return;  // Copied cells are text with a picture of them.
  event.preventDefault();
  attach(list);
});
const carries = event => !!event.dataTransfer && [...event.dataTransfer.types].includes("Files");
const droppable = () => !$("app").hidden && !$("app").inert && !document.querySelector("dialog[open]") && !take && !$("composer").hidden;
addEventListener("dragover", event => {
  if (!carries(event)) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = droppable() ? "copy" : "none";
  $("composer").classList.toggle("dropping", droppable());
});
addEventListener("dragleave", event => { if (!event.relatedTarget) $("composer").classList.remove("dropping"); });
addEventListener("drop", event => {
  if (!carries(event)) return;
  event.preventDefault();
  $("composer").classList.remove("dropping");
  if (droppable()) attach([...event.dataTransfer.files]);
});

// Dictation: GPT Transcribe turns a recording into text for the message box.

const DICTATION_RATE = 16000, DICTATION_SECONDS = 360, wave = new Voice.Wave($("wave"));

async function dictate() {
  if (take || talking) return;
  const mark = take = { thread: open, chunks: [], samples: 0, sound: null, state: "opening" };
  taking(); render(); wave.clear();
  try {
    const sound = await Voice.open({ rate: DICTATION_RATE,
      heard: pcm => {
        if (mark.state !== "recording") return;
        mark.chunks.push(pcm); mark.samples += pcm.length;
        wave.hear(Voice.level(pcm)); taking();
        if (mark.samples > DICTATION_SECONDS * DICTATION_RATE) finishTake(false);
      },
      lost: text => { notice(text, true); if (take === mark && mark.state === "recording") finishTake(false); } });
    if (take !== mark) return sound.close();
    mark.sound = sound; mark.state = "recording";
  } catch (error) {
    if (take !== mark) return;
    dropTake(); notice(error.message, true);
  }
  taking(); render();
}

function taking() {
  if (!take) return;
  const seconds = Math.floor(take.samples / DICTATION_RATE), busyNow = take.state === "opening" || take.state === "sending";
  const text = take.state === "sending" ? "Transcribing…" : `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  if ($("taking").textContent !== text) $("taking").textContent = text;
  $("taking").setAttribute("aria-live", take.state === "recording" ? "off" : "polite");
  $("keep-take").disabled = $("send-take").disabled = busyNow;
}

function dropTake() {
  if (!take) return;
  if (take.sound) take.sound.close();
  if (take.stop) take.stop.abort();
  take = null;
}

async function finishTake(send) {
  const mark = take;
  if (!mark || !["recording", "stopped"].includes(mark.state)) return;
  if (mark.sound) mark.sound.close();
  mark.sound = null;
  if (mark.samples < DICTATION_RATE * .3) { dropTake(); render(); return; }
  mark.state = "sending"; mark.stop = new AbortController();
  taking();
  try {
    const response = await request("/api/transcriptions" + (threads.has(mark.thread) ? "?thread_id=" + encodeURIComponent(mark.thread) : ""),
      { method: "POST", headers: { "Content-Type": "audio/wav" }, body: Voice.wav(mark.chunks, DICTATION_RATE), signal: mark.stop.signal });
    const { text } = await response.json();
    if (take !== mark) return;
    take = null;
    $("text").value = [$("text").value.trimEnd(), text].filter(Boolean).join(" ");
    render(); grow();
    if (send && !$("send").disabled) $("composer").requestSubmit();
    else if (matchMedia("(hover: hover)").matches) $("text").focus();
  } catch (error) {
    if (take !== mark) return;
    // The recording stays for another try, unless there was nothing in it.
    if (error.code === "invalid") dropTake(); else mark.state = "stopped";
    failed(error); taking(); render();
  }
}

$("dictate").addEventListener("click", dictate);
$("drop-take").addEventListener("click", () => { dropTake(); render(); });
$("keep-take").addEventListener("click", () => finishTake(false));
$("send-take").addEventListener("click", () => finishTake(true));

// Live: a spoken conversation. The computer runs it, this page is its microphone and speaker.

const LIVE_RATE = 24000, orb = new Voice.Orb($("orb"));
let chosenLive = null;  // Until this page is closed. The choice for good is made on the computer.
const liveModel = () => {
  return (settings.live_models || []).includes(chosenLive) ? chosenLive : settings.live_model;
};
const tell = (action, ...values) => {
  const socket = talking && talking.socket;
  if (socket && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ do: action, with: values }));
};
// Live started from home belongs to a thread that is not listed before its first message.
const here = () => !!talking && (open === talking.from || open === talking.thread_id);

async function startLive() {
  if (talking || take) return;
  const mark = talking = { from: open, thread_id: null, orb: true, muted: false, status: "Connecting…" };
  render();
  try {
    const sound = await Voice.open({ rate: LIVE_RATE,
      heard: pcm => {
        if (talking !== mark) return;
        if (!mark.muted) orb.hear(Voice.level(pcm));
        const socket = mark.socket;
        if (socket && socket.readyState === WebSocket.OPEN && socket.bufferedAmount < 4 * LIVE_RATE) socket.send(pcm.buffer);
      },
      played: loud => orb.hear(loud),
      lost: text => { if (talking === mark) hangUp(text); } });
    if (talking !== mark) return sound.close();
    mark.sound = sound;
  } catch (error) {
    if (talking === mark) hangUp(error.message);
    return;
  }
  stayAwake(); connectLive();
}

function connectLive() {
  const mark = talking, old = mark.socket;
  const socket = mark.socket = new WebSocket(location.origin.replace("http", "ws") + "/api/voice");
  if (old) old.close();
  mark.sound.clear();
  Object.assign(mark, { connected: false, status: "Connecting…" });
  socket.binaryType = "arraybuffer";
  const current = () => talking === mark && mark.socket === socket;
  socket.onopen = async () => {
    if (choosing) await choosing.catch(() => {});
    if (!current()) return socket.close();
    socket.send(JSON.stringify({ generation, model: liveModel(), thread_id: mark.from === HOME ? undefined : mark.from }));
  };
  socket.onmessage = ({ data }) => {
    if (!current()) return;
    if (typeof data !== "string") return mark.sound.play(new Int16Array(data));
    const message = JSON.parse(data);
    if (message.kind === "ended") return hangUp(message.message);
    if (message.kind === "interrupt") mark.sound.clear();
    if (message.kind === "state") {
      if (message.connected && !mark.connected && mark.muted) tell("mute", true);
      Object.assign(mark, { thread_id: message.thread_id, connected: message.connected, status: message.status });
      if (joined()) return;
    }
    voice();
  };
  socket.onclose = () => { if (current()) hangUp("Voice ended, because the connection was lost."); };
  render();
}

// The first spoken task lists the thread, so home turns into it.
function joined() {
  if (!talking || talking.from !== HOME || !threads.has(talking.thread_id)) return false;
  talking.from = talking.thread_id;
  if (open !== HOME) return false;
  show(talking.thread_id).catch(failed);
  return true;
}

function hangUp(message) {
  const mark = talking;
  if (!mark) return;
  talking = null;
  if (mark.socket) mark.socket.close();
  if (mark.sound) mark.sound.close();
  if (mark.lock) mark.lock.release().catch(() => {});
  if (message) notice(message, true);
  render();
}

async function stayAwake() {
  const mark = talking;
  try {
    const lock = await navigator.wakeLock.request("screen");
    if (talking === mark) mark.lock = lock; else lock.release();
  } catch (error) { /* The screen may turn off, as this browser decides. */ }
}

function voice() {
  const round = here() && (talking.orb || atHome());
  const back = !round && $("composer").hidden;
  $("voice").hidden = !round; $("scroll").hidden = round; $("composer").hidden = round;
  if (back) grow();  // A hidden box has no height to measure.
  $("call").hidden = !talking;
  if (round) $("latest").hidden = true;
  orb.show(round && !$("drawer").classList.contains("open"));  // Behind the drawer it would only keep the blur busy.
  if (!talking) return;
  const state = talking.status || (talking.muted ? "Microphone off" : "Listening");
  if ($("call-state").textContent !== state) $("call-state").textContent = state;
  const label = !here() ? "Voice is on" : atHome() ? "" : round ? "Show chat" : "Show voice";
  if ($("turn-view").textContent !== label) $("turn-view").textContent = label;
  $("turn-view").disabled = !label;
  if ($("mute").getAttribute("aria-pressed") !== String(!talking.muted) || !$("mute").firstChild) {
    $("mute").setAttribute("aria-pressed", String(!talking.muted));
    $("mute").replaceChildren(icon(talking.muted ? "muted" : "mic"));
  }
  const spoken = threads.get(talking.from), plan = (spoken && spoken.model ? spoken : settings.new_thread || {}).mode === "subscription";
  const models = plan ? [] : settings.live_models || [], choice = liveModel();  // A plan answers with its own voice model.
  $("live-model").hidden = plan;
  if ($("live-model").children.length !== models.length) $("live-model").replaceChildren(...models.map(model => {
    const option = make("option", "", model.replace("gpt-live", "GPT-Live"));
    option.value = model;
    return option;
  }));
  if ($("live-model").value !== choice) $("live-model").value = choice;
}

$("talk").addEventListener("click", startLive);
$("hang-up").addEventListener("click", () => hangUp());
$("mute").addEventListener("click", () => {
  if (!talking) return;
  talking.muted = !talking.muted;
  if (talking.sound) talking.sound.mute(talking.muted);
  tell("mute", talking.muted); voice();
});
$("turn-view").addEventListener("click", () => {
  if (!talking) return;
  if (here()) { talking.orb = !talking.orb; stuck = true; render(); return; }
  talking.orb = true;
  if (talking.from === HOME) home(); else show(talking.from).catch(failed);
});
$("live-model").addEventListener("change", () => {
  chosenLive = $("live-model").value;
  if (talking && talking.sound) connectLive();
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden || !talking) return;
  if (talking.sound) talking.sound.resume();
  stayAwake();
});

load().catch(error => { $("sign-in").hidden = false; if (error.code !== "refused") failed(error); });
