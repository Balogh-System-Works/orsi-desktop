# Desktop completion integrity

> Historical investigation through 3c8608c. Its decision rules were replaced by
> [How a Desktop run ends](completion-architecture.md). The notes on execution,
> workers, recovery and diagnostics still apply.

This investigation covers Desktop Workstation at 5bde742 and the changes on
`codex/completion-integrity-investigation`. Portable v1.0.0 still uses the frozen
source pin. No releases, new dependencies, global listeners, telemetry, database
migrations or concurrency limits are part of the change.

## Execution and authority

| Boundary | Code and responsibility |
| --- | --- |
| Window and thread | `app/ui/threads.py` ThreadCoordinator selects a view. `app/ui/workstation.py` WorkstationRuntime.start admits one worker for that service and moves it to QThread. _advance rejects another sender or task/run identity. cancel and revoke stop work. Closing the window need not end a turn. |
| Request | `app/conversation/orchestrator.py` ConversationService.run, _run_turn and _run_agent_turn use ConversationStore.begin_turn, select the workspace policy, build _model_request, and pass literal goal_request, session_id and turn_id to AgentRuntime.run. Ordinary _run_chat_turn is separate. Model admission, disabled tools, attachment or policy failure and an unfit context can stop work before a call. |
| Identity and replay | `app/agent/bootstrap.py` build_agent_runtime creates per-session registry and approval manager and can share the workstation executor. `app/orchestration/runtime.py` AgentRuntime.run holds a session gate and leases RunStore. command_identity hashes conversation and turn. RunStore.begin binds an independent run_id. Duplicate terminal commands return the cached or persisted outcome. Uncommitted interruptions and pending or uncertain operations cannot be replayed as safe work. |
| Model and tools | _turn_capabilities filters enabled definitions. AgentRuntime._execute snapshots them, applies host location privacy, and admits the transcript. `app/orchestration/provider_turn.py` ProviderTurn.decide handles one reply. Transport loss, malformed calls, incomplete streams, model or context limits, cancellation, reference guards, deadlines and exhausted correction budgets can stop or redirect the loop. A provider finish alone cannot finish a task. |
| Dispatch | `app/orchestration/store.py` start_tools, dispatch_tool and settle_tools bind proposals to run-scoped nodes, check result identity and record pending, running, completed, failed, uncertain or stopped work. `app/agent/tool_host.py` ToolHost._process_call, _authorize and _execute_authorized enforce scope, approval, execution and cancellation. Parallel groups settle before the next provider request. A successful tool transport may still contain a failed check. |
| Artifact ownership | Filesystem receipts supply canonical paths and saved hashes. _requirements also recognizes literal shell saves and explicit formats. `app/agent/goals.py` observe_goal and replay_goal project mutations, scenarios, revisions, supersession and invalidation from this run. There is no universal manifest for arbitrary shell exports. File ownership here means association with a receipt, never exclusive control over a shared directory. |
| Verification | `app/capabilities/project_verification.py` ProjectVerifyCapability runs approved commands. ProjectInspectCapability binds approval to a target, starts a disposable worker and validates captures. ProjectAssessCapability records a model judgment for delivered IDs. `app/agent/inspection_images.py` takes images by internal call, checks bytes after projection and joins acknowledgments by opaque ID and digest. `app/agent/verification_summary.py` inspection_records joins assessments to the replayed revision. |
| Compaction and resume | `app/conversation/compaction.py` TaskCompactor.build retains instructions and receipt references. RunStore.save_continuation binds the source, ordered node digests, progress and checkpoint chain. resumable_continuation validates scope and settled evidence before explicit recovery. A newly submitted reply without a committed boundary can make restart unsafe. Pixels are never checkpointed. |
| Decision | AgentRuntime._execute evaluates denied reversal first, then `app/orchestration/verification_gate.py` verification_gate on the request and all settled execution calls, independent of projected model text. VerificationProgress decides whether another correction fits. The runtime checks cancellation before committing a decision. A blocked or exhausted proposal produces INCOMPLETE with unfinished fulfillment, a receipt handoff and any missing checks. An accepted proposal produces COMPLETED with unknown fulfillment. |
| Commit and display | RunStore.finish rejects outstanding or uncertain children on success. A terminal persistence failure is flagged separately. ConversationService stages receipts and formats unfinished progress. `app/conversation/store.py` finish_turn atomically publishes the first outcome and assistant message, retaining calls and committed file references. `app/ui/threads.py` status displays Running, Awaiting approval, Stopping and saved terminal state. `app/conversation/status_dashboard.py` counts naturally settled unfinished runs in execution completion and separately tracks unfinished work. That metric cannot certify delivery. |

The active gate uses the existing goal projection. VerificationSummary is optional
descriptive metadata and can be dropped under history pressure. CompletionMetadata
describes provider behavior. The old CompletionReview and validate_review_evidence
support historical records. The task-engine controller is not another approval
vote in this T3 agent loop. No legacy history format was removed.

## History and evidence

- b28c81c separated provider and turn outcomes. 73e882f established single
  finalization. defe873 removed generic final-reply review. 9db1041 added
  acknowledged screenshots and 3c5e6c2 enabled assertion-only browser work.
  b2122e3 recorded scoped limitations while still accepting a terminal response.
  a2e4ea2 tightened web evidence. Page text in the final window and successful
  search remain distinct from a document or UI inspection.
- 578a2c0 retained the runtime across tray reattachment. 61a6d8f introduced
  isolated concurrent Desktop sessions, 6ead8a4 removed the cap, 7cd9277 and
  4f61900 narrowed serialization, and f72acb0 allowed approved parallel web reads.
  A project directory or a provider ID alone cannot identify a run. Reuse of
  a provider ID in separate sessions is expected. No evidence justified
  restoring global serialization.
- b7b8682, a347d54 and 6217c99 protected settled work during interruption
  and replay. 405fb84 added direct PDF rendering, isolated Office conversion,
  page evidence and listener ownership. Its terminal path still reported
  limitations as metadata. 5bde742 introduced the scoped gate. A reporting
  rule that kept an answer despite limitations became unsafe when reused to
  admit a mandatory check. The new correction counters were local variables
  missing from the older compaction snapshot.
- [Earlier incident review](artifact-verification.md) records the absent PDF
  viewer, a wrong listener and a 404 with insufficient attribution. Its Office
  environment predates the local engine used here. No attributable production
  trace was available in the checkout's visible log locations. Private profile
  and audit content was not exported or mined. The measurements below are from
  synthetic tasks with real local workers and scripted provider replies.

## Findings and repairs

| Status | Observation and decision |
| --- | --- |
| Confirmed | A clean last page hid an earlier assessed defect. Equal-sized sets of page numbers could also conceal inconsistent page totals. Count only in-range distinct pages for a consistent path, digest and total. Carry findings across current batches. A defect counts toward coverage and blocks an unqualified finish. |
| Confirmed | A later failed browser request could fall through to an old pass. The gate now evaluates the newest relevant attempt. Static http.server targets distinguish decoded entry paths and compare a structured save hash with the entry response. A missing backend applies across sibling entries. |
| Confirmed | A disabled checker could leave a fabricated model success sentence intact with a qualification appended. A missing browser driver got generic retry guidance. Withhold untrusted terminal prose on mandatory failure, retain structured progress, and distinguish absent tools, denied requests, unavailable infrastructure, unreachable previews, HTTP 404, invalid arguments, inconsistent evidence, timeouts, unreadable documents, interrupted checks and findings. |
| Confirmed in code and exercised after repair | A rendering worker checked the source before and after rendering but the gate had no later metadata check. The host now stamps approved document identity, size, mtime and link count and checks the same authorized resolved file before acceptance. A replacement during the final answer required another approved render and assessment. No new file contents are read at commit. |
| Confirmed in code and exercised after repair | Soft compaction could strip pending captures before first submission. Defer that soft trigger while the current request fits. Hard bounds remain authoritative. Undelivered pixels require recapture. Store the request digest, retry counts, opaque progress keys and decisions in RunContinuation.progress. A committed restart keeps the two no-progress and six total correction bounds. Older snapshots have no preceding correction history. |
| Reproduced independently | Wrong root and missing file both returned 404. A stopped external listener returned navigation failure. Sandbox listener lookup produced ownership-unavailable. The native worker distinguished all three conditions. A 404 alone proves neither expiration nor a defective file. |
| Not reproduced in these fixtures | Wrong-run evidence, duplicate writes on repeated completion, premature sibling teardown, incorrect click or screenshot ownership, or a time-dependent loss of the tool registry. Concurrent isolation tests passed. No proof that concurrency caused the reported incidents. |
| Unresolved | Authentication expiry, third-party plugin lifetime, provider quality, resource pressure on other machines and an actual hour-long workload were not measured. The registry describes enabled capabilities. A worker launch or approved inspection establishes operational availability. No external plugin heartbeat was added. |

## Recovery and maintenance

The worker in `app/runtime/inspection_worker.py` creates a fresh browser context
per call. `app/runtime/preview_listener.py` checks the port before start and
confirms the listener belongs to the approved process or job. Keep HTTP,
WebSocket, redirect and process ownership checks intact. A 404 warrants checking
the root and encoded relative path. A dead listener needs a new approved
inspection with an owned server. Never infer that a shell child survives
shell completion. Reinitialization goes through normal tool proposals and
approvals. No invisible fallback, background retry or write replay is performed.

`app/runtime/document_inspection.py` checks the approved revision, renders PDF
pages through Qt and reopens Office packages. LibreOffice uses disposable
profiles and copies under the existing workstation slot bound. Check locks,
prerequisites and limits before retrying a failed worker. A failed conversion
does not diagnose corruption. Assess the exact delivered pages again after
an edit. Calc recalculation and visible print review cannot establish arbitrary
formula correctness. Compare expected values independently. Do not retry
a denial or treat a file listing as a visual pass.

For local diagnosis select the conversation and turn in the authorized store.
Use command_identity to locate the run. Join nodes by internal node_id to
settled result.call_id. Verification nodes include proposed_ms and resolved_ms
in Unix milliseconds. The node records capability and tool state. The receipt
contains the artifact digest, screenshot identity, assertion outcomes or
worker failure and, when available, preview PID and ownership. Each ordered
AgentRunResult.verification_decisions entry records the time, receipt prefix
length, pending count, fixed cause categories and retry, exhausted, blocked
or accepted decision. Its position within run_id identifies the attempt.
Replay that prefix in order to compare successive states. The final status
remains authoritative, including cancellation before any decision. Conversation
history stores settled calls beside the outcome. Use the same profile storage,
encryption, retention and deletion lifecycle. Never share raw receipts, private
paths, images, user prompts, credentials or URLs in diagnostics.

Remaining limits include English scope inference, opaque scripts, ambiguous
unnamed deliverables, transformed browser builds and external listeners.
A stat stamp cannot detect an in-place rewrite preserving all metadata or a
change after the last check. Desktop does not lock user files through response
publication. A failure handoff can omit useful model narrative and lists at
most 20 file/check lines. Correction limits bound rejected finishes, while
ongoing tool generation remains subject to existing runtime budgets.

## Reproduction on a provisioned Windows checkout

Use the compatible Desktop Python, bundled Chromium and verified local
LibreOffice. Follow CONTRIBUTING.md for pinned pytest dependencies. Use a
fresh task-owned base directory on each invocation. Pytest clears an existing
base directory. Check the case budget before executing. The following runs
the new 20 cases with scripted providers and enables the real one-minute wait.

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
$env:ORSI_TEST_IDLE_MINUTE = '1'
$base = Join-Path 'state' ('pytest-integrity-' + [guid]::NewGuid().ToString('N'))
& ./runtime/python/python.exe -I -B -c "import sys; sys.path.extend(['.','state/pytest-deps']); import pytest; sys.exit(pytest.main(sys.argv[1:]))" -p no:cacheprovider --basetemp $base tests/test_completion_integrity.py --durations=10
```

For baseline reproduction, use the first five tests against 5bde742 with
the new test module available. The old implementation accepts stale or
contradictory evidence or asks for an unavailable tool. Run the same five
on this branch. For the live faults, test_artifact_verification.py includes
wrong listener, startup, stale endpoint, missing file, wrong root, parallel
canvas interactions and cancellation. test_office_preview.py checks real
conversion, expected printed values versus stale caches and cancellation.
Run on a host that permits local listener identity queries. Preserve failure
if ownership cannot be established. Clean only the verified synthetic base
directory after checking results.

## Results and scope

| Workload | Observed result |
| --- | --- |
| Five decision regressions | 0/5 correct before, 5/5 after. The initial disabled-tool fixture disabled the entire catalog, so it was rerun with filesystem.stat enabled to actually reach the gate. |
| Four native preview fault cases | 4/4 correctly identified on the baseline and in regression. Three sandbox runs instead reported unavailable listener ownership. The worker already rejected error pages. The admission defect involved old passes. |
| Live recovery | An actual HTTP 404, 60 seconds idle and an approved corrected URL took 63.97 seconds with unchanged source. Replacement during the final answer required two PDF inspections in 1.08 seconds. |
| Simulated elapsed minutes / concurrent sessions | 1/1, 5/2, 15/4, 30/6 and 60/10. All five groups passed. The 23 sessions used real filesystem metadata, PDF rendering, delivery, scripted assessment, repeated provider IDs and persisted receipts. Measured group durations were 0.65, 0.69, 0.85, 1.07 and 1.69 seconds. The clock jump stands in for research time. It does not simulate network load or physical aging. |
| Focused regression | 139/139 passed during implementation across gate, artifact, Office, thread, Portable frozen source, inspection delivery and selected checkpoint suites. Six live Office conversions took 25.14 seconds. Three existing Qt deprecation warnings concerned setActiveWindow. |
| Final checks | 16/16 passed across the gate, outage and two encrypted storage cases. The extended group ran 92 cases across the new tests, scoped completion, T3 orchestration and visual hardening. 91 passed immediately. The old furniture test exhausted a scripted model after an unreviewed mobile capture. Updated it to exercise two corrections and assert an unfinished handoff, retaining its visual assertions. It passed on rerun. Three additional multi-window/encrypted checkpoint cases passed. A privacy fixture originally triggered deterministic text projection instead of a checkpoint. Keeping its input inside the soft-pressure range exercised a real checkpoint and the pixel-exclusion assertions passed. |

299 pytest case executions including baseline probes, intermediate failures,
parameterized cases and reruns. 199 preceded the extension and 100 followed.
The initial focused collection including test_project_verification.py could
not import psutil in the managed runtime. A compatible local psutil 7.2.2
was subsequently available on the test process search path. Exact command
approval and timeout cleanup of parent and child processes passed. No
dependency was installed. The legacy missing-preview test expects a different
browser installation path and was not run. Live preview recovery was exercised
with the bundled browser in test_completion_integrity.py. No paid model calls or
full-repository test run. These figures measure the fixtures and do not
estimate a production failure rate.

## Change inventory

- `app/agent/contracts.py` and `app/orchestration/store.py` hold bounded
  decision metadata and verification node timing.
- `app/agent/verification_summary.py` validates cumulative coverage.
- `app/capabilities/project_verification.py` binds document metadata.
- `app/orchestration/verification_gate.py` classifies receipts, selects
  attempts, checks coverage and maintains the correction budget.
- `app/orchestration/runtime.py` integrates final decisions, delivery and resume.
- `tests/test_completion_integrity.py` adds fault and lifecycle coverage.
  `tests/test_visual_hardening.py` and `tests/test_auto_compaction.py` align
  existing fixtures with the exercised paths.
- `ARCHITECTURE.md` and this report describe the contract and maintenance.
