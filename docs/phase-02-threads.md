# Phase 02 · Threads and observability

## Integration and baseline

Reviewed all 12 changed files and the Phase 01 report. The initial checkout
was clean on codex/phase-01-shared-runtime, one commit ahead of local and live
origin/main at 978ebc0. Only one worktree. Product owner accepted Phase 01,
including stopping Live and microphone capture on detach. Fast-forwarded main,
pushed main alone and verified GitHub returned 578a2c0caf69fdebf634c806f556185091822de6.
Deleted the merged local branch. Created codex/phase-02-threads-observability
at that revision in this checkout, to retain locally for review.

Portable v1.0.0 still resolves to afff027d and the 894-blob digest matches the
pin. The local recovery tag remains c757f60. No tag updates. Carry forward
the two accepted archive-audit failures and the Qt focus fallback warning.
Windows sign-in, Explorer restart, sleep, real provider and audio hardware
and fresh online Portable deployment remain release checks.

The 56-case Phase 01 matched selection plus the eight offscreen workstation
cases on unchanged 578a2c0 yielded 62 passes and the same two failures at
test_privacy_security.py line 596. Reserve another 64 executions for comparison.
Use at most 72 other cases including reruns and native checks. Reuse the
installed CPython 3.12.16 and Qt runtime. Disposable synthetic data lives
under state/phase02 and will be removed. Expected scratch below 100 MiB.

## Findings and plan

- ProfileApplication currently controls one view and WorkstationRuntime per
  unlock. Keep one installation owner, tray, profile, vault and lifecycle.
  Introduce a profile-scoped coordinator. Retain the original Qt conversation
  surface per open thread for drafts, media, composer, history, review and voice.
  Show only the selected surface. Switch without moving signal connections.
- ConversationService owns its run lock, cancellation, active turn, skill and
  reference selections, request measurements, workspace boundary, documents
  and compaction context. Its inference adapter also has mutable text, activity,
  recipient, cancellation and attachment bindings. Give each thread its own
  service and adapter. Use the existing configuration and profile stores for
  defaults. Never change recipients implicitly to continue old history.
- AgentRuntime owns task caches, run gate and lifetime cancellation. ToolHost
  owns manual review state. Share the profile's journaled executor across
  separately composed runtimes. The scheduler checks resource conflicts
  across threads and retains poison and replay checks.
  Never construct a second recovery journal over live calls. The original
  two-turn limit was removed in the navigation follow-up below.
- The active store historically snapshots to archives on replacement. Open
  additional conversations on their own canonical archive path. Keep existing
  title rules, attachment identity, evidence handling, scope checks, recovery
  and vault-backed metadata. Block deletion of open records. Require explicit
  user action for checkpoint continuation.
- Build theme-aware collapsible navigation and inspector using the existing
  layout. Scope telemetry by thread, keep host sampling independent, avoid
  model calls, and constrain background Git inspection to local read-only
  operations. Validate on native Windows and inspect synthetic screenshots.
- Run focused tests for isolation, cancellation, settings, restart and conflict
  handling, followed by matched regression checks and artifact cleanup.

## Implementation log

The initial four offscreen cases exercised two live streams, the third-turn
limit, switch, detach, cancellation and both encrypted profile transitions.
Three passed. The two-review fixture did not reach manual review with a write
inside the application installation. Move the test document to its own
synthetic workspace and check the exact files and approval IDs. The inspector
samples host counters every four seconds and requests an isolated local Git
read on selection or refresh. No provider requests are used for telemetry.

The corrected Windows review and streaming cases both passed. The first
five renders showed a small inspector glyph and a stale placeholder before
the second turn settled. Replaced the glyph with a mirrored history icon and
requested the existing worker admission signal for immediate title updates.
The restart, Git, selected accounting, encrypted startup and pin checks passed.
The conflict fixture initially submitted two permitted reads, then used an
insufficient allow decision for a write. Retained the busy assertion and
tested two explicitly approved write-class requests. The second returned
EXECUTOR_BUSY, with zero invocations. Seven other targeted recipient,
workspace and startup checks passed. Execution count through this point
is 84 including the baseline, failed attempts and reruns.

## Delivered boundaries and file map

| Owner | Implementation and timing |
| --- | --- |
| Desktop | `app/ui/profile_application.py` retains one application, installation owner, tray, profile lifecycle and selected runtime. Each unlocked session keeps one native window. `ThreadCoordinator` switches between conversation pages inside it. Quit waits for all views. |
| Unlocked profile | `app/startup.py` composes a new service and adapters using the same profile, agent features and skill registry. `app/vault/session.py`, `credentials.py` and `profiles.py` track live stores, protect open history, and propagate saved credential policy, replacement and deletion across connection bindings. User-entered keys remain connection-local. |
| Capability execution | `app/agent/bootstrap.py` and `tool_host.py` give each thread a private approval manager, registry bound to its own model, task state and cancellation lifetime. The profile shares review policy, journal, executor, write reservations, replay protection, poison and recovery review. Only the primary owns executor shutdown. |
| Provider | `app/inference/hybrid.py` selects the archived mode without connecting. Existing recipient checks continue to gate requests. `openai_backend.py` and `openai_rate_limits.py` share a locked numeric quota ledger for the same saved recipient version while separating stream observers, runners, recipient revisions, request state and prompt cache namespaces. Rate waits release the lock. |
| Thread | `app/conversation/store.py` keeps the original startup record and opens other IDs at their existing hashed archive paths. A scope change creates a different record when required. Attachments, histories, evidence, working directory, compaction, questions, sources, accounting and run IDs follow their owner. `titles.py` applies the original localized fallback and 28-character budget to transient labels. |
| Navigation | `app/ui/threads.py` handles admission, unread activity and selection. `thread_panels.py` provides search, grouping, rename, release of idle secondary views, resume and independent toggles. Closing a thread preserves history. The primary remains available for the unlock. The profile's `state/thread_view_v1.json` holds panel preferences and unread IDs. Below 1,150 pixels the most recently requested panel takes priority. |
| Presentation | `app/ui/workstation.py` and `main_window.py` route each worker to its own runtime, draft, preview, progress, context gauge and inline panel. Switching hides the previous view with the same microphone and Live shutdown as tray detach. Model and response choices update that view and saved defaults for future views. Existing views retain their choices. Profile review changes apply to future decisions, leaving pending approvals intact. |
| Shared settings | `app/ui/settings_panel.py` guards profile web changes while siblings work. `personal_profile.py`, `desktop_update.py` and `portable_deployment.py` check sibling activity before deletion or maintenance. Desktop deployment controls changed. Frozen Portable source and release references did not. |
| Inspector | `app/ui/observability.py` reads Windows system-time deltas, physical RAM, application-volume free space and runtime state. One sampler survives selection. Thread data comes from actual worker phases, the context gauge, recorded request totals and measured cached input. No missing reading is treated as an observed zero. The sources list is a short projection of draft and saved files, skills, delivered references and successful capability names. |
| Verification | `tests/test_threads.py` uses temporary installations, profiles, scripted models, synthetic documents, real capability approval and execution, Windows Qt and a temporary Git repository. This document records integration, implementation and verification. |

Desktop admits one turn per thread with no fixed limit across threads.
Available memory, provider quotas and local model capacity still apply.
The shared executor admits independent tools across threads without a fixed
concurrency cap. Each individual filesystem batch still has a bounded pool
for parallel reads. No automatic replay is introduced. Durable interrupted records and
uncertain operations retain existing evidence and review gates. A verified
checkpoint in the workstation requires explicit Resume. Ordinary closed
conversations reopen for reading and a new user turn. Saved voice tasks remain
view-only.

Git inspection uses bundled Git on a worker with a three-second process timeout,
disposable metadata, isolated configuration and disabled optional locks. It
looks only at the selected local root. A generation check discards stale
results. It lists up to three changed paths. Submodules, linked worktrees,
network drives, protected paths, large indexes and some unusual refs or object
stores can lack readings. Filters and repository-specific settings are deliberately
excluded, so the projection can differ from a configured Git client. Refresh
after external edits.

## Verification record

Used the existing Windows runtime, local pytest dependencies and isolated
scratch with caching and plugin autoload disabled. Count includes every
executed parameter and rerun. No automatic full suite. The matched selection
is the Phase 01 regression list in [the previous report](phase-01-workstation.md)
plus `tests/test_workstation.py -k "not native_tray"`.

| Run | Cases | Result |
| --- | ---: | --- |
| Unmodified baseline | 64 | 62 passed, 2 accepted archive failures |
| Initial offscreen and native fixtures | 6 | 5 passed, 1 write fixture corrected above |
| Storage, startup, conflict and recipient checks | 14 | 12 passed, 2 conflict fixture failures corrected above |
| Quota, cancellation, accounting and compaction | 12 | 12 passed |
| Native Windows with real tray and compact layout | 10 | 10 passed |
| Reopened attachment, Git and path layout | 1 | Passed |
| Explicit resume, uncertain dispatch, encrypted recovery and titles | 13 | 13 passed |
| Native Windows final thread module | 11 | 11 passed |
| Live context display and short no-repository label | 1 | Passed on Windows |
| Matched regression | 64 | 61 passed, 2 accepted failures and one shutdown regression |
| Shutdown correction and concurrent switching | 4 | 4 passed |
| **Total** | **200** | **192 passes, 8 failed executions including repeats and corrected fixtures** |

The matched run exposed a construction failure that could orphan an inference
engine. The primary runtime now belongs to ProfileApplication before it calls
the window factory. A child build failure explicitly releases its new runtime.
Reran all three entry-point cleanup variants and the two-stream switching case.
The last result for each matched case is 62 passing and the original two
failures. There was no second full matched run after this correction.

Both parameters of
`test_delete_archive_cascades_run_nodes_and_handles_managed_backup_choice`
still fail at `tests/test_privacy_security.py:596` because the expected run node
is unavailable. Assertions were preserved. The Phase 01 exception was
accepted for that phase only. This remains an open issue for Phase 02 review.
Qt also warns about the retained setActiveWindow focus fallback.

### Follow-up on window flicker

The original switch hid the current window and activated a different one.
A native Windows regression test captured a Hide event on the first new
thread click. With the stacked pages, creation and repeated switches kept
the same visible window, native handle, position and size. The test also
checks separate drafts, maximized navigation, restore and tray reattachment.

After the fix, three focused native cases, 28 offscreen cases and all 12
thread cases on Windows passed. These runs overlap and used synthetic data.

### Follow-up on slow thread loading

The Desktop view now builds widgets for the latest six messages. **Load
earlier messages** prepends the next page. The service keeps the full
conversation and applies the same model context rules as before. The view
retains loaded pages and drafts when switching away and back. New pages
start inside the existing window with styling applied before construction
of the controls.

On native Windows, a synthetic thread with 120 messages took 7.94 seconds
to open before this change and 1.09 seconds in the final run. A 600-message
thread took 1.08 seconds. Switching back took 0.05 and 0.13 seconds,
respectively. These are individual timings from selection through the
first Qt event processing pass, with a scripted backend, repeated Markdown
and code blocks. They exclude provider and model startup and do not predict
latency for every archive.

All 13 Windows thread cases and 35 focused offscreen cases passed. The
encrypted paging test checks message order, revision changes, draft
retention, continued access to the first message and paging after a reply.

### Follow-up on concurrent threads and navigation

The sidebar lists **Active** threads first, including approvals, running
turns, stopping turns and answer visualizations. **Inactive** includes idle
drafts, finished conversations and saved history. Each group sorts by the
latest message, using creation time for empty threads. Opening, renaming
and closing leave that order intact. Message times also recover the order
of archives whose previous open time replaced their update time. Workspace
names appear beside status and search still matches workspace paths.

Once Desktop saves the first prompt, the sidebar shows a locally derived
subject while the selected model refines it in the user's language. For
example, a request to create a workspace and build a warehouse simulation
starts as **Warehouse Simulation**. The title helper filters setup and
restrictions from the naming request. The task receives the full prompt.
If the model copies the opening or a discarded restriction, Desktop uses
the local subject. A title can remain unavailable without a clear subject.

The separate naming request has no tools and uses up to 1,200 characters
from both ends of a long prompt. If the name exceeds 24 characters, Desktop
asks the same model to shorten it once, then keeps whole words that fit. The
local model runs before the reply
under the turn lock with a 64-token limit. Cloud naming can run alongside
the reply and may use billable tokens. The OpenAI client uses a separate
transport with the original recipient and shared rate limits.

Automatic names follow the original conversation ID even when a workspace
change archives the conversation before the title arrives. If encrypted
tool receipts are pending, Desktop displays the name and waits for the
next successful checkpoint before saving it.

Existing names are preserved. **Suggest title** requests an editable preview
for an idle thread using the first user message in the current workspace.
Confirm to save it or cancel to keep the previous name. Opening a saved
thread never requests a new title.

All 14 native Windows thread tests passed, including three simultaneous
scripted streams. All 27 title cases and three overlapping thread cases
passed offscreen. The approval test now waits for keyboard focus after
tray restoration before sending Enter. A broader run passed 60 of 65.
The same five failures reproduced with the original code at `22ce9c7` and
remain open. They cover hidden sidebar refresh, the encrypted snapshot
failure fixture, a history write error and two provider error expectations.

### Tool scheduling across threads

The shared executor has no fixed limit on concurrent calls between threads.
Commands, project checks, file inspections and web research can run together
in the same working directory. A read can see an earlier version of a file
or miss a file that has yet to be created. To check a finished change, read
the file again after the writer reports success.

Structured file tools reserve only the paths they change. Writes to separate
files in the same directory run together. Writes to the same path or existing
file ID wait in arrival order, including writes through hard links. A copy
reserves its destination. A move reserves both endpoints together. Removing
an empty directory conflicts with creating an entry directly inside it.
Deployments reserve the profile's saved state and the remote paths they
change. The local build directory remains available.

Shell commands and project scripts do not declare their output paths.
Use structured file tools when edits need coordination across threads.
Commands can still race with one another or a file tool, including through
background jobs. Text writes recheck the approved file identity before
publication. On Windows, creating a new file also fails if another process
creates it first. Exact text edits recheck both identity and contents.
Operating system sharing rules, machine capacity and provider limits apply.

When a call waits, its own progress timeline shows **Tool usage queued up**
once. This event contains no arguments or file names and stays out of
model history. The original request continues automatically when admitted
and reports the usual result. The queue retains the exact authorization
and never retries an operation. Changes to approved files can invalidate
the request. Cancellation, task deadlines, shutdown and review gates still
apply. The tool execution timeout starts after admission.

The journal keeps queued mutations authorized until dispatch. A crash
during that wait is recoverable as an interruption before execution.
Resource claims stay held through result publication so a waiting call
can see a predecessor's uncertain outcome before it starts.

Six native PowerShell commands reached a rendezvous without queue events
in one folder and again in six separate folders. While all six commands
were active in the shared folder, two more threads created and inspected
a file there without waiting. In a mixed test, two
editors targeted the same file while other threads read it, created and
checked a sibling file, and ran a simulated web search. Only the second
editor waited. The first edit invalidated the second editor's approval.
Six Desktop threads held concurrent writes, then saved six distinct files
and receipts. Only the
test fixture extended the write timeout to accommodate opening six views.
The tests also covered queue order, unrelated work passing a waiter,
cancellation, changed targets, unknown outcomes and timeline events for
single and batched calls. The incomplete-response case of
`test_rejected_tool_proposals_never_enter_public_history` failed to raise
the expected error both here and at `44c94a7`. It remains open and was
excluded from the final Windows rerun.

### Interrupted operations and cloud recovery

An uncertain shell outcome pauses new changes across the unlocked profile.
Use **Review interrupted operations** to identify the command and check its
effects before acknowledging it. The same operation ID refers to one call
even when the notice appears in several views. Reads remain available.
After a confirmed command exit, process-tree release and output collection,
Desktop retries temporary Windows locks on the worker's private folder up
to six times over 3.15 seconds. Only folder cleanup is retried. If it still
fails, the affected thread keeps the exit code and reports that temporary
files may remain. Other threads can continue. An uncertain command outcome
still requires review across the profile.

An interrupted cloud proposal is discarded before dispatch. Desktop can
request two smaller proposals per turn. It can request a third only for
provider interruptions with a successful tool result since the first
interruption. An output cutoff, a lack of progress or pending review prevents
the extension. Each new proposal still needs its own authorization.

During recovery, the model gets a smaller schema for file contents, edit
fragments and shell commands. An oversized replacement is discarded and
the next proposal stays within the same limits. Consecutive oversized
proposals count toward the existing protocol failure limit. A batch of
individually small operations can be proposed again under normal schemas.
Normal parallel calls resume after a valid replacement.

For new failures, **Copy technical details** can include `turn.tool_stop`.
It distinguishes an uncertain tool result, blocked recovery and exhausted
recovery. When available, it includes the operation type, elapsed milliseconds
and failure stage. Individual requests can also include `recovery_level`
and `recovery_rejection` (`oversized` or `batch`). The report excludes
commands, paths, output and exception text.

### Parallel public web requests

Cloud threads can run independent searches and page reads at the same
time. There is no shared web worker cap. Each web-only batch can use the
full native response capacity of 16 tool calls. The model chooses how many
to submit. Reads that depend on a search result need a later request.
Mixed tool proposals and repeated identical calls retain serial handling.

Desktop reviews each query or URL separately in proposal order. Approved
requests start without waiting for later reviews. Worker results return
to the model in proposal order, including individual denials and failures.
Each worker keeps its own process, pipes, timeout and cancellation checks.
Web settings, cloud mode, credential screening, public destination checks
and exact approval still apply. Changes to required skill references stop
further dispatch while already approved results are collected.

DuckDuckGo and individual sites can challenge, refuse or rate-limit
requests. A refusal applies to the reported request. Desktop does not
automatically retry it or forward a query to another provider.

Verification used simulated public responses. One batch overlapped 16
searches and six threads overlapped 18. Six Windows worker processes
returned distinct synthetic results through their own pipes. The final
64 focused checks also covered denial, cancellation, changed references,
failure during dispatch and ordered result retention. Live site availability
was outside these checks.

### Threads opened on request

When asked, O.R.S.I. can open new threads with `thread.open` and start work
in them. Each call opens one thread and there is no fixed limit. The new
thread gets a title and complete instructions as its first message. It
inherits the workspace folder and the local or cloud mode, but cannot see
the original conversation. It runs in the background without changing the
selected thread.

Opening a thread follows the tool approval setting. In manual review, the
title and full instructions are shown first. Tools used inside the new
thread keep their own approvals. A thread opened this way cannot open more
until the user writes in it. If it would need a new API key or a different
recipient, the instructions stay there as an unsent draft.

A completed background thread is unloaded to free memory and stays in the
sidebar with its history. It remains loaded while selected, failed,
awaiting review, holding a draft or running a background command. In local
mode, each open thread loads its own model.

### First-message naming verification

All 16 native Windows thread tests passed. A final offscreen run passed
47 cases covering titles, follow-ups, encrypted evidence and three thread
scenarios. The sidebar showed **Warehouse Simulation** with local naming
paused and kept that label after a simulated model returned a restriction.
A mock cloud stream also confirmed that the name saved before the reply
finished. These checks used synthetic profiles and no live model calls.

Two rate-limit simulations expected a wait that did not occur in the
21-request and 32-step scenarios. Both failures also reproduced with the
original modules from `16f8750`. Their assertions remain unchanged.

### Visual review

Eight local PNGs under `state/phase02-screenshots/` are review deliverables
excluded from Git. Verified the retained copies by hash, removed the
37,987,865-byte task scratch tree under `state/phase02/` and verified its
absence. The synthetic review panel includes the local fixture
path. No actual user conversation or provider was used. Captures used
QWidget.grab on visible Windows Qt windows with the normal tray installed.
Inspected the composer, panel toggles, selected and unread rows, two live
streams, two simultaneous review requests, keyboard approval, attachment,
Git and usage display at 1440 × 900 and 860 × 670. A long path initially
overlapped the directory caption. It now has a separate row with a shortened
label and a full accessible value and tooltip. The active context estimate
updates when the worker publishes its budget.

| File | View |
| --- | --- |
| concurrent.png | Two running threads in Field notes |
| approval.png | Independent pending writes and selected operation preview |
| unread.png | A stopped turn and a completed unread sibling |
| workspace.png | Reopened document, Git branch, changes, tokens and cache |
| threads.png, inspector.png, chat.png | Left only, right only and both collapsed |
| compact.png | Narrow layout with the inspector selected |

### Integrity and readiness

Verified remote main and both local main references at 578a2c0. Neither
implementation branch was present remotely. Portable tag object
266e7e543e0ed2218964393cdcb929764ea7854c peels to
afff027dff93a0eaec1c0efbe8beaaf65dcca838. Reconstructed the pinned manifest
from all 894 blobs, with CMD line endings as shipped, and matched
`e81e16bc8eb91168a87f7c79c3661cd0a99c6401d59e34f788fbfb4827cc775a`.
The recovery commit remains c757f60f612e90d488b2890c9080e7d1bab6a129.
The dedicated local Phase 02 branch is retained in the original checkout for
review. No extra worktree, detached checkout, new tag or Phase 02 push.

Ready for product-owner review and Phase 03 design. The profile-scoped
coordinator, session IDs, isolated runtimes and read-only projections are
extension points. This change adds no memory service, daemon, session API,
network integration or web client. Keep these release checks open.

- Repeat concurrent work with a real provider and two local models. Measure
  GPU capacity, cold opens and long-history switching. Each open thread keeps
  its own Qt view and adapter, so memory rises with open views. Close idle
  secondary threads to release backends. Large archives can take time to open.
- Exercise Live, push-to-talk, dictation and real devices through a switch,
  lock and tray close. Confirm microphone release and retained text turns.
- Check alternate themes, languages, DPI, mixed monitors, Windows sign-in,
  Explorer restart and sleep recovery. New panel labels currently use English.
- Recheck multi-workspace projects and actual deployment on a clean Windows
  installation. Run the existing online Portable release checks separately.
- Resolve or explicitly disposition the archive issue before release. Approve
  integration separately after reviewing these findings.

On 26 December 2026 the product owner reported that the hands-on checks passed:
sleep and resume, Windows sign-in, microphone and Live voice while switching and
locking, and several threads with a real provider. No test output was recorded.
