"use strict";
// A bare client for the session API. Everything from O.R.S.I. is shown as plain text.
const $ = id => document.getElementById(id);
const threads = new Map();
let generation = null, stream = null, open = null, older = null, pending = null, sent = null, shown = 0;

function notice(text) { $("notice").textContent = text || ""; $("notice").hidden = !text; }

async function call(path, values) {
  const options = values === undefined ? {} :
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(values) };
  const response = await fetch(path, { credentials: "same-origin", ...options });
  const result = await response.json();
  if (response.ok) return result;
  const error = new Error(result.message || "That didn't work.");
  error.code = result.error;
  error.wait = response.headers.get("Retry-After");
  throw error;
}

function screen(name) {
  for (const id of ["sign-in", "list", "thread"]) $(id).hidden = id !== name;
  $("back").hidden = name !== "thread";
  $("sign-out").hidden = name === "sign-in";
}

function signedOut() {
  if (stream) stream.close();
  stream = null; open = null; generation = null; pending = null; sent = null;
  threads.clear();
  $("threads").replaceChildren(); $("messages").replaceChildren(); $("preview").textContent = "";
  $("title").textContent = "O.R.S.I.";
  screen("sign-in");
}

function failed(error) {
  if (error.code === "refused") return signedOut();
  notice(error.code ? error.message : "No connection to O.R.S.I.");
  if (error.code === "stale" || error.code === "gap") load().catch(() => {});
}

async function load() {
  const snapshot = await call("/api/snapshot");
  generation = snapshot.generation;
  threads.clear();
  for (const thread of snapshot.threads) threads.set(thread.thread_id, thread);
  follow(snapshot.cursor);
  if (open && open !== "new" && threads.has(open)) await show(open);
  else if (open === "new") render();
  else list();
}

function follow(cursor) {
  if (stream) stream.close();
  stream = new EventSource("/api/events?cursor=" + encodeURIComponent(cursor));
  const on = (kind, act) => stream.addEventListener(kind, event => act(JSON.parse(event.data)));
  on("thread", thread => {
    const before = threads.get(thread.thread_id);
    const same = before && before.run && thread.run && before.run.run_id === thread.run.run_id;
    threads.set(thread.thread_id, { ...thread, partial_text: same ? before.partial_text : "" });
    // Reload once a message is saved and again when its run ends.
    const saved = same && !before.run.turn_id && thread.run.turn_id;
    if (open === thread.thread_id && before && (saved || before.run && !same)) show(open).catch(failed);
    else render();
  });
  on("text", part => {
    const thread = threads.get(part.thread_id);
    if (!thread) return;
    thread.partial_text = part.replace !== undefined ? part.replace : (thread.partial_text || "") + part.append;
    if (open === part.thread_id) partial(thread);
  });
  on("removed", gone => { threads.delete(gone.thread_id); if (open === gone.thread_id) list(); else render(); });
  on("signed_out", signedOut);
  on("closed", () => { signedOut(); notice("O.R.S.I. is locked or closing. Unlock it on the computer."); });
  on("gap", () => load().catch(failed));
  stream.onopen = () => notice("");
  stream.onerror = () => {
    if (!stream) return;
    if (stream.readyState !== EventSource.CLOSED) return notice("Reconnecting…");
    stream = null;  // Refused. A snapshot tells whether to sign in or to catch up.
    setTimeout(() => load().catch(failed), 2000);
  };
}

function list() { open = null; screen("list"); $("title").textContent = "O.R.S.I."; render(); }

function render() {
  if (!$("list").hidden) {
    const rows = [...threads.values()].sort((a, b) => a.activity_at < b.activity_at ? 1 : -1).map(thread => {
      const item = document.createElement("li"), button = document.createElement("button"), state = document.createElement("small");
      button.textContent = thread.title;
      state.textContent = thread.state;
      button.append(state);
      button.addEventListener("click", () => show(thread.thread_id).catch(failed));
      item.append(button);
      return item;
    });
    $("threads").replaceChildren(...rows);
    return;
  }
  const thread = threads.get(open), review = thread && thread.approval;
  $("title").textContent = thread ? thread.title : "New thread";
  $("stop").hidden = !(thread && thread.run);
  $("stop").disabled = !!(thread && thread.run && thread.run.stopping);
  $("send").disabled = !!(thread && thread.run);
  $("review").hidden = !review;
  $("operation").textContent = review ? review.capability + (review.resource ? " · " + review.resource : "") : "";
  $("preview").textContent = review ? review.preview || "" : "";
  $("review").dataset.approval = review ? review.approval_id : "";
  if (thread) partial(thread);
}

function message(item) {
  const row = document.createElement("li");
  row.className = item.role;
  row.textContent = item.content;
  return row;
}

function partial(thread) {
  let row = $("partial");
  if (!thread.run) { if (row) row.remove(); return; }
  if (!row) { row = message({ role: "assistant", content: "" }); row.id = "partial"; $("messages").append(row); }
  row.textContent = thread.partial_text || thread.state + "…";
}

async function show(id) {
  const turn = ++shown;
  open = id;
  const page = await call(`/api/threads/${encodeURIComponent(id)}/messages`);
  if (turn !== shown || open !== id) return;
  older = page.next_cursor;
  $("messages").replaceChildren(...page.messages.map(message));
  const run = (threads.get(id) || {}).run;
  if (sent && sent.run_id === (run && run.run_id) && !page.messages.some(item => item.turn_id && item.turn_id === run.turn_id))
    $("messages").append(message({ role: "user", content: sent.text }));  // Accepted, but not saved yet.
  $("earlier").hidden = !older;
  screen("thread");
  render();
  window.scrollTo(0, document.body.scrollHeight);
}

$("sign-in").addEventListener("submit", async event => {
  event.preventDefault();
  try {
    await call("/api/sign-in", { password: $("password").value });
    notice("");
    await load();
  } catch (error) {
    notice(error.wait ? `Too many attempts. Try again in ${error.wait} seconds.` : error.message);
  } finally { $("password").value = ""; }
});
$("sign-out").addEventListener("click", () => call("/api/sign-out", {}).then(signedOut, failed));
$("back").addEventListener("click", list);
$("new").addEventListener("click", () => {
  open = "new"; older = null; shown++;
  $("messages").replaceChildren(); $("earlier").hidden = true;
  screen("thread"); render(); $("text").focus();
});
$("earlier").addEventListener("click", async () => {
  const id = open;
  try {
    const page = await call(`/api/threads/${encodeURIComponent(id)}/messages?cursor=${encodeURIComponent(older)}`);
    if (open !== id) return;
    older = page.next_cursor;
    $("messages").prepend(...page.messages.map(message));
    $("earlier").hidden = !older;
  } catch (error) { failed(error); }
});
$("composer").addEventListener("submit", async event => {
  event.preventDefault();
  const text = $("text").value.trim(), thread_id = open === "new" ? undefined : open;
  if (!text) return;
  // The same text to the same thread keeps its ID until it is accepted, so a retry never sends twice.
  if (!pending || pending.text !== text || pending.thread_id !== thread_id)
    pending = { text, thread_id, request_id: crypto.randomUUID() };
  $("send").disabled = true;
  try {
    const started = await call("/api/messages", { ...pending, generation });
    pending = null;
    sent = { run_id: started.run_id, text };
    $("text").value = "";
    notice("");
    await show(started.thread_id);
  } catch (error) { failed(error); render(); }
});
$("stop").addEventListener("click", () => {
  const thread = threads.get(open);
  if (thread && thread.run) call(`/api/threads/${encodeURIComponent(open)}/cancel`, { run_id: thread.run.run_id }).catch(failed);
});
for (const [id, approved] of [["approve", true], ["deny", false]]) $(id).addEventListener("click", () => {
  const thread = threads.get(open);
  if (!thread || !thread.approval || thread.approval.approval_id !== $("review").dataset.approval) return;
  call(`/api/threads/${encodeURIComponent(open)}/decision`,
    { run_id: thread.run.run_id, approval_id: thread.approval.approval_id, approved }).catch(failed);
});
load().catch(error => error.code ? failed(error) : (screen("sign-in"), failed(error)));
