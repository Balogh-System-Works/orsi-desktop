# How an O.R.S.I. Desktop run ends

The model decides when work is finished. Its final reply ends the run and is
published. The host adds what the tool receipts show: failed checks above the
reply, gaps below it. Verification never leaves the user without the reply.

There is one exception to the first reply being the last. The host can send one
follow-up request per run when the user asked for a check in plain words, no
current result exists, and another call could produce one. The next reply is
then published, whatever the checks show.

This document replaces the policy in [balanced-completion.md](balanced-completion.md)
and the decision rules in [completion-integrity.md](completion-integrity.md).
Portable v1.0.0 is built from its own pinned source and is unaffected.

## Three separate answers

| Question | Where it is answered | Values |
| --- | --- | --- |
| Did the run end normally? | `AgentRunResult.status` | `completed`, or the reason it stopped |
| Did it do what the user wanted? | `AgentRunResult.fulfillment` | `unknown`. Receipts cannot prove this. `unfinished` is reserved for a denied file restoration. |
| What was checked? | Notes in the reply, `completion.verification`, `verification_decisions` | Passed, failed, changed afterwards, not reviewed, could not run |

A missing renderer, a denied inspection or an unreviewed page changes only the
third answer.

## What happens at the final reply

[completion_report.py](../app/orchestration/completion_report.py) reads the
request, the settled receipts and the acknowledged screenshots.

| Situation | Result |
| --- | --- |
| Nothing to add | The reply is published unchanged |
| A test or build failed, a document cannot be opened, or a visual review recorded a defect | "Failed checks" above the reply |
| A check could not run, covers older content or covers some pages | "Verification notes" below the reply |
| A requested check never ran, was given bad arguments, hit an HTTP 404 or covers changed content | One reminder, then the next reply is published with whatever notes remain |
| A requested document or visual UI check produced images that were never reviewed | One reminder to review them |
| "Every page" was requested and pages remain | One reminder that names the remaining count |
| A requested check was denied, timed out, was cancelled or has no tool | A note. No reminder, because repeating the call cannot help |
| The check was not requested | A note at most. No model request |
| The provider fails during the reminder and only checks or reads ran since | The reply that was already finished is published |
| The provider fails during the reminder after a file changed or a command ran | The stop status stands and the earlier reply is kept as partial text |

Installations can have two interpreters. In `project.verify`, `python` runs
project code and pytest. `app_python` has the document libraries. A check that
fails because `python` lacks one of them stays failed, and its result names
`app_python`. A repeated check replaces the failure only when it passes.

The reminder is recorded in the checkpoint. A restart, compaction or later tool
call does not grant a second one.

### When an earlier check is out of date

| Later operation | Test, build, UI | PDF or Office review |
| --- | --- | --- |
| `git status`, a listing, a benchmark, a commit, any other shell command | Unknown. Nothing is claimed and nothing is repeated. `stale` stays set in the metadata | The file is compared with its receipt |
| Structured edit of README, a report, a log, a PDF or an Office file in the project | Still current | Current unless it is that file |
| Structured edit of source, CSS, JavaScript or data in the project | Changed | Current unless it is that file |
| Another run of the tests or build | Uses the newest result | No effect |
| File replaced by a command, another task or another program | Unknown | Changed. The file stamp differs |
| Edit outside the project | No effect | No effect |

For documents the approved file's identity, size, modification time and link
count are compared. That works whatever performed the change, including another
thread in the same folder.

## Why runs stopped as unfinished

The reported AtlasDB run had finished its work. The host then discarded the
reply. Five rules combined.

1. `observe_goal` in [goals.py](../app/agent/goals.py) marks every receipt stale
   after any shell command. That is a safe assumption for source provenance.
   It is not evidence that a PDF changed.
2. The former gate treated a stale receipt as a missing check.
3. Requirements were inferred from English phrases and file extensions. The PDF
   was demanded and an equally stale workbook was not.
4. The correction loop asked for another pass, up to six times. The model
   inspected again, wrote down the result and committed it. The commit was a
   shell command, so everything became stale again.
5. When the corrections ran out, the host replaced the reply with a checklist.

The project's own files and Git log fit this sequence. The deliverables were
last built well before the end, the last commit recorded a page review and
changed only a report, and the tests ran once more after it. That matches a
handoff listing tests and build as passed and the PDF and UI as stale. The
private run record was not opened, so the exact request and the number of
correction rounds are not established.

### Review of the earlier changes on this branch

| Commit | Kept | Problem |
| --- | --- | --- |
| 5bde742 | Failure classes, scoped skips | Added the gate that withholds replies |
| 8feb079 | Document stamp, page and revision counting, checkpointed decisions, preview ownership checks | Made more situations block |
| 0e7450f | The idea that an unrequested gap should not block | With "verify" in the request the incident still reproduced. Without it, a clean run still opened with a list of doubts caused by its own commit |

## Before and after

Measured with [atlas_workload.py](../tests/support/atlas_workload.py), one run
each. The model is scripted. Files, shell, Git, Chromium, LibreOffice, PDF
rendering, tests and the build are real. No paid requests were made.

| Workload | 0e7450f | Now |
| --- | --- | --- |
| "Run the tests and run the build. Verify the PDF manual. Check the web app in the browser." | Unfinished, reply discarded, 42 model requests, 39 tool calls, 21.3 s | Completed, reply published unchanged, 22 model requests, 21 tool calls, 15.2 s |
| "Run the tests and run the build." | Completed, reply under a "Verification limits" list, 22 requests, 21 calls | Completed, reply published unchanged, 22 requests, 21 calls |

The scripted model reacts to a correction by repeating its checks and
committing, as the production model appears to have done. A different model
could spend more or less. The table does not estimate the price of the original
run. Real savings depend on the provider and the task.

## What can still stop, extend or change a run

Line numbers are from the commit that added this document.

| Component | Reject or replace a reply | Another request | Notes |
| --- | --- | --- | --- |
| Completion report, `runtime.py:987-1006` | No. Adds notes | One per run | The only verification decision |
| Denied restoration, `task_outcome.py:32`, `runtime.py:988` | Ends `unfinished`, reply kept | No | An approval boundary, not a check |
| Tool or format errors, `runtime.py:967` | Stops at the consecutive limit | Yes, to correct the call | Applies to malformed tool calls |
| Repeated failures, `repetition.py` | Stops as `repeated_call`, results kept | Yes, until the limit | Added later. See below |
| Transport and context retry, `runtime.py:533` | No | Yes, bounded | Provider faults only |
| Continuation guard, `runtime.py:549` | Can stop a referenced-skill run | No | Unchanged |
| Inspection argument repair, `runtime.py:1227` | No | Adds advice to the next normal request | One hint |
| Compaction | No | Summary requests | Unchanged |
| `RunStore.finish`, `store.py:476` | Refuses success with unsettled tool work | No | Protects uncertain operations |
| `_settled_partial_text`, `orchestrator.py:168` | Adds "Task unfinished" to `unfinished` runs | No | Now reached only through a denied restoration and old records |
| Grounded text and question forms, `orchestrator.py:926-930`, `:1252` | Can format or correct a reply about a file read | No | Unchanged |
| `observe_goal`, `goals.py:91` | No | No | Still marks metadata stale. Saved histories depend on these exact rules |

### Repeated failures

A call counts as failed when the tool returns an error, a command ends with a
nonzero exit code or times out, or a project check does not pass. Failures count
together when the call and the kind of failure are the same.

- After `max_identical_calls` failures (2 as shipped) the model is told once to
  change its approach.
- After three times that number (6 as shipped) the turn ends as `repeated_call`.
  Every settled result is kept, and a new message starts a new count.
- Any successful step that this turn has not done before resets the count,
  including a read. Long productive work is never stopped here. Status checks
  and repeats of an earlier successful step do not reset it.
- Tool calls and edit batches refused before anything ran stop after the same
  number of refusals in a row for the same reason.

Successful calls may repeat without a limit. A command that polls for something
by failing until it is ready can reach this limit. Waiting inside one command
does not.

## How other agents handle this

Source was read at the linked revisions on 2026-12-24. None of it was run.
This is a sample, not proof of a universal practice.

### Codex

Read locally at 392ced7. Paths are under `codex-rs`.

- A turn ends when the reply has no tool call, the provider did not ask to
  continue and no input is waiting (`core/src/session/turn.rs:690`).
- The reply is recorded before stop hooks run. A hook can ask for more work
  (`turn.rs:824-842`) but cannot remove the reply. A crashed hook does not block
  (`turn.rs:843-851`, `hooks/src/events/stop.rs`).
- No inferred verification requirement, evidence expiry or visual review rule
  was found. Testing is guided by the prompt, which says to repeat a check only
  when new changes, failures or concerns justify it.
- Long-running goals finish when the model says so (`ext/goal`). Three empty
  turns stop the goal.
- Tool errors and denials return to the model as results.
- Not determined: how clients show a reply superseded by a hook, and when the
  provider asks to continue.

### Other projects

| Project | What ends a run | Can something reject the ending? |
| --- | --- | --- |
| [OpenAI Agents SDK](https://github.com/openai/openai-agents-python/blob/3c5389f6b8a0e230aee19057358ab4b251133c25/src/agents/run_internal/turn_resolution.py#L1442-L1450) | Final output without tool calls | A guardrail raises an error. It does not ask again |
| [Gemini CLI](https://github.com/google-gemini/gemini-cli/blob/65067659da4db7a7f354379b7aa118b3cf2b749a/packages/core/src/config/config.ts#L1296) | No tool call | Optional hook. The next-speaker check is off by default |
| [Aider](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/base_coder.py#L924-L944) | No further reflection | Lint or configured tests, at most three reflections |
| [Pi](https://github.com/earendil-works/pi/blob/a6f957f279b5ae6285b0e72070719d962ba17c20/packages/agent/src/agent-loop.ts#L187-L330) | No tool call and no queued message | Only by queueing a message |
| [SWE-agent](https://github.com/SWE-agent/SWE-agent/blob/3ea751c087f32b16e039a2233dd6eefecef325d5/tools/review_on_submit_m/bin/submit#L33-L46) | `submit` | Optional review of the first submission. The next is accepted |
| [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent/blob/eea7bc9f9c5eed05a176203c4eb8734c95d26e1e/src/minisweagent/environments/local.py#L45-L56) | A completion marker | Limits only |
| [LangGraph](https://github.com/langchain-ai/langgraph/blob/2d0dc8c66c5b11e74e58dbe7fa01a09b28158d26/libs/prebuilt/langgraph/prebuilt/chat_agent_executor.py#L832-L842) | No tool call | Only nodes the developer adds |
| [OpenHands SDK](https://github.com/OpenHands/software-agent-sdk/blob/124beb3f214c2f249559138079352b855e1ee330/openhands-sdk/openhands/sdk/conversation/impl/local_conversation.py#L2999-L3165) | Finish action | Optional critic, at most three rounds. If it fails, the finish stands |
| [OpenCode](https://github.com/anomalyco/opencode/blob/c75f361db70095e918f5a75196a8b85b5c31f0ee/packages/core/src/session/runner/llm.ts#L97-L266) | No tool call | No default check found. The last step disables tools and asks for a summary |
| [Cline](https://github.com/cline/cline/blob/9989d14323e87ca176c90916100e9437751b9129/sdk/packages/agents/src/agent-runtime.ts#L849-L1040) | Completion tool or no tool call | A former double-check option, off by default, challenged only the first completion |
| [Roo Code](https://github.com/RooCodeInc/Roo-Code/blob/b867ec9145750d0ae1ff7f02d35406e9bf2a0b16/src/core/tools/AttemptCompletionTool.ts#L42-L68) (archived) | Completion tool | Yes, after a failed tool in the same turn |
| [Continue](https://github.com/continuedev/continue/blob/5522c6f44ca0ac3528b37244818fbfa39b5af470/extensions/cli/src/stream/streamChatResponse.ts#L423-L591) | No tool call | None found in the loop that was read |
| [Goose](https://github.com/aaif-goose/goose/blob/bdaead165409117679e8b6b9e127a6b66ea3b8ea/crates/goose/src/agents/state_machine/ops_stop_hook.rs#L16) | No tool call | Optional hook, at most eight denials. A goal gets one nudge |
| [Claude Code](https://code.claude.com/docs/en/hooks) (documentation only) | No tool call | Optional stop hook, overridden after eight consecutive continuations |

Reports of the same failure elsewhere informed the design. Counts and costs in
them are the reporters' own.

- [Goose 10358](https://github.com/aaif-goose/goose/issues/10358): an evidence
  gate blocked 70 times in a row. The report asks for an advisory level.
- [Goose 11697](https://github.com/aaif-goose/goose/pull/11697): every tool call
  re-armed the goal check. The fix allows one nudge per goal. The reminder here
  uses the same rule.
- [Claude Code 58637](https://github.com/anthropics/claude-code/issues/58637):
  outdated state blocked a stop 154 times.
- [OpenCode 61526](https://github.com/anomalyco/opencode/pull/61526): 33 more
  rounds after the work had passed.
- [Cline 11546](https://github.com/cline/cline/issues/11546): users who want a
  way to reject an early finish. That need is why one reminder remains.

## Alternatives considered

| Option | Decision |
| --- | --- |
| Keep the mandatory gate and tune it | Rejected. A host that cannot know whether a command changed a file would still discard finished work |
| Downgrade only unrequested gaps (0e7450f) | Rejected. The word "verify" brought the incident back |
| Remove all completion logic | Rejected. A failed test or a false claim of review could pass without comment, and a forgotten explicit check would not be noticed |
| Report only, never remind | Close. One reminder was kept because an explicit instruction is a requirement and a single request is a small, fixed cost |
| Fingerprint the whole project after each command | Not justified. It adds I/O to every command and still cannot tell which changes matter |
| User-configured stop hooks | A new feature with its own security review. Not needed for this fault |

## Maintenance

- Keep one decision point. Do not add a second component that can reject a
  settled reply.
- `requested_checks` recognizes instructions at the start of a clause and a few
  forms such as "tests must pass". Before adding a pattern, consider its cost.
  A missed phrase loses a reminder. A false match costs one request. Neither
  can block a reply.
- A new failure kind belongs in `failure_class` with wording in `_UNFINISHED`.
  Add it to `_CORRECTABLE` only when a different call could succeed.
- Do not change `observe_goal`. Reopening a saved conversation replays it and
  requires an identical result.
- `VerificationDecision` keeps the values `exhausted` and `blocked` so old
  records still open. New runs write `retry` (the reminder), `qualified` and
  `accepted`.

### Test changes

`test_verification_gate.py` and `test_balanced_completion.py` tested the removed
gate directly. [test_completion_report.py](../tests/test_completion_report.py)
covers the same receipts under the new rules, and
[test_completion_scenarios.py](../tests/test_completion_scenarios.py) runs thirty
reviewed situations. Its `SCENARIOS` table names the test for each.

| Former expectation | Now |
| --- | --- |
| A missing or stale required check ends `unfinished` and the reply is dropped | The reply is published with a note after one reminder |
| Any shell command makes every check stale | Unknown for code and UI. Documents are compared directly |
| A source edit requires a test run, a file type requires an inspection | Only the user's own words request a check |
| Up to two corrections without progress, six in total | One reminder |
| "Verify the PDF" requires every page | Partial coverage is stated. "Every page" is enforced with the reminder |
| A defect or failed command blocks the reply | It appears above the reply |
| Each saved HTML file needs its own browser check | Dropped. One UI check answers a request to check the UI |
| A disabled inspection tool withholds the reply | The reply is published and the missing result is stated |

In `test_completion_integrity.py` the fault, concurrency, compaction and restart
tests remain. Two expectations changed: a restart keeps the spent reminder, and
notes follow the reply. A replaced document is now recorded as `stale`.

### Run the tests

Use the provisioned runtime from [CONTRIBUTING.md](../CONTRIBUTING.md) and a new
base directory, because pytest clears an existing one.

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
$base = Join-Path 'state' ('pytest-completion-' + [guid]::NewGuid().ToString('N'))
& ./runtime/python/python.exe -I -B -c "import sys; sys.path.extend(['.','state/pytest-deps']); import pytest; sys.exit(pytest.main(sys.argv[1:]))" -p no:cacheprovider --basetemp $base tests/test_completion_report.py tests/test_completion_scenarios.py tests/test_completion_integrity.py
```

## Known limits

- Request recognition and the added notes are in English. In other languages
  no reminder is sent, and notes about recorded checks still appear.
- After a shell command, code and UI freshness is unknown. The reply does not
  say so. The metadata does.
- A false statement by the model is published. When a receipt contradicts it,
  the note says so. Without a receipt or an explicit request there is nothing
  to compare it with.
- A document rewritten with the same size and timestamps is not detected.
- When tests ran through the shell, no reminder is sent and the note says that
  no check result was recorded. The host does not interpret command output.
- "Create an app that lets users open PDFs and run tests" reads as a request to
  run tests and can cost one reminder.
- After a crash between the reminder and the next reply, the earlier reply
  stays in the transcript but is not published on its own.
